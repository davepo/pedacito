"""Defensive, authorized local-network (LAN) checks for Security Mode.

This module is intentionally separate from :mod:`pedacito.security_mode` so
that the local host scanner keeps its frozen zero-network guarantee (it never
imports a network client and always reports ``network_calls == 0``).

Everything here is scope-gated through ``security_mode.validate_scope``:

* Only loopback, RFC1918 private IPv4, IPv6 ULA, Tailscale ``100.64.0.0/10``
  and ``*.ts.net`` targets are accepted; public/invalid targets are refused.
* Non-loopback targets require explicit confirmation (``confirm_scope=True``).
* ``offline=True`` performs no network calls at all (and never calls injected
  probes either).
* A ``*.ts.net`` hostname is resolved only when scope is confirmed, and if any
  resolved address is not private/Tailscale/loopback the host is refused
  closed without ever contacting it.
* Remediation never mutates host/config state: actions are previews only and
  require explicit consent plus a caller-supplied executor and explicit action
  ids. Export and hosted review require explicit consent; hosted review makes
  no outbound call without a caller-supplied sender.
"""

from __future__ import annotations

import copy
import hashlib
import ipaddress
import json
import os
import re
import socket
import ssl
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import fileio, security, security_mode

__all__ = [
    "DEFAULT_PORTS",
    "SEVERITY_ORDER",
    "SecurityScopeError",
    "apply_remediation",
    "build_remediation_plan",
    "compute_diff",
    "default_baseline_path",
    "diff_baselines",
    "explain_finding",
    "export_report",
    "load_baseline",
    "prepare_hosted_review_preview",
    "redact_report_for_export",
    "render_baseline_diff_text",
    "render_diff_text_report",
    "render_lan_diff_report",
    "render_lan_diff_text",
    "render_lan_text_report",
    "request_hosted_review",
    "save_baseline",
    "scan_and_diff",
    "scan_lan",
    "validate_lan_targets",
]

SecurityScopeError = security_mode.SecurityScopeError

SEVERITY_ORDER = ("critical", "high", "medium", "low", "info")

#: Default defensive port list (services commonly exposed on small LANs,
#: databases, remote admin, and local LLM/admin HTTP endpoints).
DEFAULT_PORTS = (
    22, 80, 443, 445, 3389, 5432, 3306, 6379, 27017, 11434, 1234, 13305,
    8080, 8000, 3000,
)

_TLS_PORTS = {
    443, 8443, 9443, 4443, 6443, 2376, 993, 995, 465, 636, 8883, 5671,
}
_HTTP_PORTS = {
    80, 443, 3000, 8000, 8080, 8081, 8443, 9443, 11434, 1234, 13305,
}
_LLM_SERVICES = {
    11434: ("Ollama", "/api/tags"),
    1234: ("LM Studio", "/v1/models"),
    13305: ("Lemonade", "/api/v1/models"),
}
_ADMIN_HTTP_PORTS = {8080, 8000, 8081}
_SENSITIVE_PORTS = {
    445: "SMB file sharing",
    3389: "RDP remote desktop",
    5432: "PostgreSQL database",
    3306: "MySQL/MariaDB database",
    6379: "Redis database",
    27017: "MongoDB database",
}
_SERVICE_NAMES = {
    22: "SSH",
    80: "HTTP",
    443: "HTTPS",
    445: "SMB",
    3389: "RDP",
    5432: "PostgreSQL",
    3306: "MySQL/MariaDB",
    6379: "Redis",
    27017: "MongoDB",
    11434: "Ollama local LLM",
    1234: "LM Studio local LLM",
    13305: "Lemonade local LLM",
    8080: "HTTP admin/dev server",
    8000: "HTTP admin/dev server",
    3000: "HTTP dev server",
}
_WEAK_PROTOCOLS = {
    "sslv2", "sslv3", "tlsv1", "tlsv1.0", "tlsv1.1", "tls1", "tls1.0",
    "tls1.1",
}
_MAX_CIDR_HOSTS = 256
_LATEST_REPORT: dict[str, Any] | None = None


def _remember_latest_report(report: dict[str, Any]) -> None:
    global _LATEST_REPORT
    _LATEST_REPORT = copy.deepcopy(report)


def latest_report() -> dict[str, Any] | None:
    """Return the most recent in-process LAN scan report, if any."""
    return copy.deepcopy(_LATEST_REPORT) if _LATEST_REPORT is not None else None


def clear_latest_report() -> None:
    global _LATEST_REPORT
    _LATEST_REPORT = None


# ---------------------------------------------------------------------------
# Scope validation and target expansion
# ---------------------------------------------------------------------------

def validate_lan_targets(targets, confirm_scope: bool = False) -> list[str]:
    """Validate LAN targets, refusing public/invalid/empty target sets.

    Reuses :func:`pedacito.security_mode.validate_scope`: only loopback,
    RFC1918, IPv6 ULA, Tailscale ``100.64.0.0/10`` and ``*.ts.net`` targets
    are accepted. Non-loopback targets require ``confirm_scope=True``.
    """
    raw = targets
    if isinstance(raw, str):
        raw_list: list = [raw]
    elif raw is None:
        raw_list = []
    else:
        try:
            raw_list = list(raw)
        except TypeError:
            raw_list = [raw]
    if not raw_list:
        raise SecurityScopeError("at least one LAN target is required")
    normalized = security_mode.validate_scope(
        raw_list, confirm_scope=bool(confirm_scope))
    if not normalized:
        raise SecurityScopeError("at least one LAN target is required")
    return normalized


def _target_kind(target: str) -> str:
    low = target.strip().lower().rstrip(".")
    if low == "localhost":
        return "loopback"
    if low.startswith("*.") or low.endswith(".ts.net"):
        return "tailscale"
    if "/" in target:
        try:
            net = ipaddress.ip_network(target, strict=False)
        except ValueError:
            return ""
        return security_mode._classify_network(net)
    try:
        ip = ipaddress.ip_address(target)
    except ValueError:
        return ""
    return security_mode._classify_ip(ip)


def _expand_targets(targets: list[str]) -> list[dict[str, Any]]:
    expanded: list[dict[str, Any]] = []
    for target in targets:
        kind = _target_kind(target)
        if "/" in target and kind:
            try:
                net = ipaddress.ip_network(target, strict=False)
            except ValueError:
                continue
            try:
                host_count = max(net.num_addresses - 2, 0)
            except Exception:
                host_count = net.num_addresses
            if net.version == 4 and host_count > _MAX_CIDR_HOSTS:
                raise SecurityScopeError(
                    f"CIDR target {target!r} expands to {host_count} hosts; "
                    f"limit is {_MAX_CIDR_HOSTS} hosts per authorized scan")
            if net.version == 6 and net.num_addresses > _MAX_CIDR_HOSTS:
                raise SecurityScopeError(
                    f"IPv6 CIDR target {target!r} is too large; limit is "
                    f"{_MAX_CIDR_HOSTS} hosts per authorized scan")
            hosts = list(net.hosts()) if net.num_addresses > 1 else [net.network_address]
            for host in hosts[:_MAX_CIDR_HOSTS]:
                expanded.append({
                    "host": str(host),
                    "scope_target": target,
                    "kind": security_mode._classify_ip(host) or kind,
                    "contact": str(host),
                    "is_hostname": False,
                })
            continue
        display = "127.0.0.1" if target.strip().lower() == "localhost" else target
        expanded.append({
            "host": display,
            "scope_target": target,
            "kind": kind,
            "contact": None if ("/" not in target and _is_ip(display)) else None,
            "address": display if _is_ip(display) else None,
            "is_hostname": not _is_ip(display),
        })
    return expanded


def _is_ip(value: str) -> bool:
    try:
        ipaddress.ip_address(str(value).strip().strip("[]").split("%", 1)[0])
        return True
    except ValueError:
        return False


def _resolve_target_addresses(host: str, *, timeout: float) -> tuple[list[str], str]:
    """Resolve a validated hostname to allowed addresses only.

    Returns ``(addresses, error)``. Loopback ``localhost`` needs no DNS; a
    ``*.ts.net`` name is resolved only after scope validation, and any public
    or non-allowed result is refused closed (an error string is returned).
    """
    low = host.strip().lower().rstrip(".")
    if low == "localhost":
        return ["127.0.0.1"], ""
    if low.startswith("*."):
        return [], f"refusing wildcard Tailscale target {host!r}: name is not resolvable"
    if _is_ip(host):
        ip = ipaddress.ip_address(host.strip().strip("[]").split("%", 1)[0])
        if not security_mode._classify_ip(ip):
            return [], f"refusing non-private/public address {host!r}"
        return [str(ip)], ""
    # Only *.ts.net hostnames reached here because validate_scope refused all
    # other arbitrary hostnames.
    if not low.endswith(".ts.net"):
        return [], f"refusing non-Tailscale hostname {host!r}"
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except OSError as exc:
        return [], f"could not resolve {host!r}: {type(exc).__name__}: {exc}"
    addresses: list[str] = []
    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        addr = str(sockaddr[0])
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError:
            return [], f"refusing invalid resolved address {addr!r} for {host!r}"
        if not security_mode._classify_ip(ip):
            return [], (
                f"refusing {host!r}: DNS resolved to non-private/public "
                f"address {addr}")
        if addr not in addresses:
            addresses.append(addr)
    if not addresses:
        return [], f"could not resolve {host!r} to a private/Tailscale address"
    return addresses, ""


# ---------------------------------------------------------------------------
# Default network probes (bounded timeouts; privately scoped callers only)
# ---------------------------------------------------------------------------

def _default_port_probe(host: str, port: int, timeout: float) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _cert_name_to_text(name) -> str:
    if not name:
        return ""
    try:
        parts = []
        for rdn in name:
            for key, value in rdn:
                parts.append(f"{key}={value}")
        return ", ".join(parts)
    except Exception:
        return str(name)


def _default_tls_probe(host: str, port: int, timeout: float) -> dict | None:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE

    def _attempt(context) -> dict | None:
        sock = None
        try:
            sock = socket.create_connection((host, port), timeout=timeout)
            sock.settimeout(timeout)
            with context.wrap_socket(sock, server_hostname=host) as ssock:
                sock = None
                der = ssock.getpeercert(binary_form=True)
                protocol = ssock.version() or ""
                cipher_info = ssock.cipher()
                cipher = cipher_info[0] if cipher_info else ""
                decoded: dict[str, Any] = {}
                if der:
                    pem = ssl.DER_cert_to_PEM_cert(der)
                    tmp_path = ""
                    try:
                        with tempfile.NamedTemporaryFile(
                                "w", suffix=".pem", delete=False,
                                encoding="ascii") as tmp:
                            tmp.write(pem)
                        # The temporary file is closed before its name is
                        # passed to OpenSSL (Windows sharing violation guard).
                        tmp_path = tmp.name
                        decoded = ssl._ssl._test_decode_cert(tmp_path)  # type: ignore[attr-defined]
                    except Exception:
                        decoded = {}
                    finally:
                        if tmp_path:
                            try:
                                os.unlink(tmp_path)
                            except OSError:
                                pass
                not_after = str(decoded.get("notAfter") or "")
                expired = False
                if not_after:
                    try:
                        expired = ssl.cert_time_to_seconds(not_after) < time.time()
                    except (ValueError, OSError):
                        expired = False
                subject = _cert_name_to_text(decoded.get("subject"))
                issuer = _cert_name_to_text(decoded.get("issuer"))
                self_signed = bool(subject and issuer and subject == issuer)
                return {
                    "subject": subject,
                    "issuer": issuer,
                    "not_after": not_after,
                    "expired": expired,
                    "self_signed": self_signed,
                    "protocol": protocol,
                    "cipher": cipher,
                    "fingerprint": (hashlib.sha256(der).hexdigest()
                                    if der else ""),
                }
        except Exception:
            return None
        finally:
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass

    result = _attempt(ctx)
    if result is not None:
        return result
    # Best-effort legacy protocol detection: if modern TLS failed, try weak
    # protocols so a legacy-only endpoint is still inventoried honestly.
    for version_name in ("TLSv1_1", "TLSv1"):
        version = getattr(ssl.TLSVersion, version_name, None)
        if version is None:
            continue
        try:
            legacy = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            legacy.check_hostname = False
            legacy.verify_mode = ssl.CERT_NONE
            legacy.minimum_version = version
            legacy.maximum_version = version
            try:
                legacy.set_ciphers("DEFAULT:@SECLEVEL=0")
            except ssl.SSLError:
                pass
        except Exception:
            continue
        result = _attempt(legacy)
        if result is not None:
            return result
    return None


def _default_banner_probe(host: str, port: int, timeout: float) -> str:
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            sock.settimeout(timeout)
            if port in _HTTP_PORTS and port not in _TLS_PORTS:
                try:
                    req = (f"HEAD / HTTP/1.0\r\nHost: {host}\r\n"
                           "Connection: close\r\n\r\n").encode("ascii")
                    sock.sendall(req)
                except OSError:
                    pass
            try:
                data = sock.recv(512)
            except OSError:
                data = b""
            return data.decode("utf-8", errors="replace").strip()[:256]
    except Exception:
        return ""


def _default_http_probe(host: str, port: int, scheme: str,
                        timeout: float) -> dict[str, Any]:
    path = "/"
    if port in _LLM_SERVICES:
        path = _LLM_SERVICES[port][1]
    request = (
        f"GET {path} HTTP/1.1\r\n"
        f"Host: {host}:{port}\r\n"
        "User-Agent: pedacito-security-mode\r\n"
        "Accept: */*\r\n"
        "Connection: close\r\n\r\n"
    ).encode("ascii", errors="replace")
    raw = b""
    try:
        sock = socket.create_connection((host, port), timeout=timeout)
        sock.settimeout(timeout)
        if scheme == "https":
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            sock = ctx.wrap_socket(sock, server_hostname=host)
        with sock:
            sock.sendall(request)
            chunks: list[bytes] = []
            total = 0
            while total < 4096:
                try:
                    chunk = sock.recv(1024)
                except OSError:
                    break
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
            raw = b"".join(chunks)
    except Exception as exc:
        return {
            "status": 0,
            "unauthenticated": False,
            "body_preview": "",
            "error": f"{type(exc).__name__}: {exc}",
        }
    head, _, body = raw.partition(b"\r\n\r\n")
    status = 0
    first_line = head.split(b"\r\n", 1)[0].decode("latin-1", errors="replace")
    parts = first_line.split()
    if len(parts) >= 2 and parts[1].isdigit():
        status = int(parts[1])
    preview = body[:256].decode("utf-8", errors="replace").strip()
    unauthenticated = 200 <= status < 300
    return {
        "status": status,
        "unauthenticated": unauthenticated,
        "body_preview": preview,
    }


# ---------------------------------------------------------------------------
# Findings, explanations, summary
# ---------------------------------------------------------------------------

def _risk_texts(kind: str, evidence: str, host: str, port: int,
                lang: str = "en") -> str:
    texts = {
        "tls_expired": {
            "en": ("The TLS certificate presented by {host}:{port} is "
                   "expired. Clients cannot reliably verify this service and "
                   "may be trained to click through certificate warnings. "
                   "Observed: {evidence}"),
            "es": ("El certificado TLS presentado por {host}:{port} está "
                   "caducado. Los clientes no pueden verificar este servicio "
                   "de forma fiable y pueden acostumbrarse a ignorar avisos "
                   "de certificado. Observado: {evidence}"),
        },
        "tls_self_signed": {
            "en": ("The TLS certificate on {host}:{port} is self-signed, so "
                   "it does not chain to a trusted authority and is easy to "
                   "impersonate on the LAN. Observed: {evidence}"),
            "es": ("El certificado TLS de {host}:{port} es autofirmado, por "
                   "lo que no encadena con una autoridad de confianza y es "
                   "fácil de suplantar en la LAN. Observado: {evidence}"),
        },
        "tls_weak_protocol": {
            "en": ("{host}:{port} negotiated an obsolete TLS protocol below "
                   "TLS 1.2, which has known cryptographic weaknesses. "
                   "Observed: {evidence}"),
            "es": ("{host}:{port} negoció un protocolo TLS obsoleto anterior "
                   "a TLS 1.2, con debilidades criptográficas conocidas. "
                   "Observado: {evidence}"),
        },
        "unauthenticated_llm": {
            "en": ("An unauthenticated local LLM endpoint is reachable at "
                   "{host}:{port}. Anyone on the reachable network segment "
                   "can run prompts/models and consume host resources or "
                   "read loaded model context. Observed: {evidence}"),
            "es": ("Hay un endpoint LLM local sin autenticación accesible en "
                   "{host}:{port}. Cualquiera en el segmento de red "
                   "alcanzable puede enviar prompts/modelos y consumir "
                   "recursos o leer el contexto cargado. Observado: "
                   "{evidence}"),
        },
        "unauthenticated_admin": {
            "en": ("An unauthenticated HTTP administration/dev endpoint is "
                   "reachable at {host}:{port}. It may expose settings, "
                   "files or command surfaces to the LAN. Observed: "
                   "{evidence}"),
            "es": ("Hay un endpoint HTTP de administración/desarrollo sin "
                   "autenticación accesible en {host}:{port}. Puede exponer "
                   "ajustes, archivos o superficies de comandos a la LAN. "
                   "Observado: {evidence}"),
        },
        "sensitive_service": {
            "en": ("A sensitive service port is open on {host}:{port}. "
                   "Databases, file sharing or remote-desktop services "
                   "reachable from the LAN expand the attack surface. "
                   "Observed: {evidence}"),
            "es": ("Hay un puerto de servicio sensible abierto en "
                   "{host}:{port}. Bases de datos, archivos compartidos o "
                   "escritorio remoto accesibles desde la LAN amplían la "
                   "superficie de ataque. Observado: {evidence}"),
        },
        "open_port": {
            "en": ("An open TCP port was observed on {host}:{port}. Review "
                   "whether this service needs to be reachable on the LAN. "
                   "Observed: {evidence}"),
            "es": ("Se observó un puerto TCP abierto en {host}:{port}. "
                   "Revisa si este servicio necesita ser accesible en la LAN. "
                   "Observado: {evidence}"),
        },
        "offline": {
            "en": ("LAN scanning was requested in offline mode, so no hosts "
                   "or ports were contacted and no network calls were made. "
                   "Observed: {evidence}"),
            "es": ("El escaneo LAN se solicitó en modo sin conexión, por lo "
                   "que no se contactaron hosts ni puertos y no se hicieron "
                   "llamadas de red. Observado: {evidence}"),
        },
        "resolution_refused": {
            "en": ("Target {host} was refused closed because it could not be "
                   "resolved to a confirmed private/Tailscale address. "
                   "Observed: {evidence}"),
            "es": ("El objetivo {host} se rechazó porque no pudo resolverse "
                   "a una dirección privada/Tailscale confirmada. "
                   "Observado: {evidence}"),
        },
    }
    table = texts.get(kind, texts["open_port"])
    template = table["es"] if str(lang).lower().startswith("es") else table["en"]
    return template.format(host=host, port=port, evidence=evidence)


def _make_finding(finding_id: str, severity: str, category: str,
                  title: str, detail: str, remediation: str,
                  *, evidence: str, status: str = "warning",
                  risk_kind: str = "open_port", host: str = "",
                  port: int = 0) -> dict[str, Any]:
    risk_en = _risk_texts(risk_kind, evidence, host, port, "en")
    risk_es = _risk_texts(risk_kind, evidence, host, port, "es")
    finding = security_mode._finding(
        finding_id, severity, category, title, detail, remediation,
        status=status, risk_explanation=risk_en, evidence=evidence)
    finding["risk_explanation"] = risk_en
    finding["risk_en"] = risk_en
    finding["risk_es"] = risk_es
    return finding


def explain_finding(finding: dict, lang: str = "en") -> str:
    """Plain-language EN/ES risk explanation for one finding."""
    if not isinstance(finding, dict):
        return str(finding or "")
    key = "risk_es" if str(lang).lower().startswith("es") else "risk_en"
    text = finding.get(key)
    if not text and key == "risk_es":
        text = finding.get("risk_explanation")
    if not text and key == "risk_en":
        text = finding.get("risk_explanation")
    if not text:
        text = finding.get("detail") or finding.get("title") or ""
    return str(text or "")


def _summary(findings: list[dict], checks: list[dict]) -> dict[str, int]:
    def _sev(item: dict) -> str:
        sev = str(item.get("severity") or "info").strip().lower()
        return sev if sev in SEVERITY_ORDER else "info"

    summary = {sev: sum(1 for f in findings if _sev(f) == sev)
               for sev in SEVERITY_ORDER}
    summary["total"] = len(findings)
    summary["skipped"] = sum(
        1 for f in findings if str(f.get("status") or "") == "skipped")
    _ = checks
    return summary


def _check(name: str, status: str, detail: str) -> dict[str, str]:
    return security_mode._check(name, status, detail)


def _base_lan_report(*, offline: bool, scope: list[str]) -> dict[str, Any]:
    return {
        "ok": True,
        "mode": "lan",
        "offline": bool(offline),
        "scope": list(scope or []),
        "hosts": [],
        "findings": [],
        "checks": [],
        "network_calls": 0,
        "summary": {
            "critical": 0, "high": 0, "medium": 0, "low": 0, "info": 0,
            "total": 0, "skipped": 0,
        },
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }


def _refused_lan_report(reason: str, *, offline: bool,
                        targets: list[str]) -> dict[str, Any]:
    report = _base_lan_report(offline=offline, scope=list(targets or []))
    report["ok"] = False
    report["refused"] = True
    report["error"] = str(reason)
    report["checks"] = [_check("scope_validation", "error", str(reason))]
    report["summary"] = _summary([], report["checks"])
    return report


def _is_weak_protocol(protocol: str) -> bool:
    proto = str(protocol or "").strip().lower().replace(" ", "")
    if not proto:
        return False
    if proto in _WEAK_PROTOCOLS:
        return True
    if proto.startswith(("sslv", "tlsv1.0", "tlsv1.1")):
        return True
    try:
        if proto.startswith("tlsv"):
            version = float(proto[4:])
            return version < 1.2
    except ValueError:
        pass
    return False


def _service_label(port: int) -> str:
    return _SERVICE_NAMES.get(port, f"TCP service on {port}")


def _normalize_ports(ports) -> list[int]:
    if ports is None:
        return list(DEFAULT_PORTS)
    out: list[int] = []
    for item in ports:
        try:
            port = int(item)
        except (TypeError, ValueError):
            continue
        if 1 <= port <= 65535 and port not in out:
            out.append(port)
    return out or list(DEFAULT_PORTS)


def scan_lan(
    targets,
    confirm_scope: bool = False,
    *,
    timeout: float = 1.0,
    ports=None,
    offline: bool = False,
    probe=None,
    tls_probe=None,
    banner_probe=None,
    http_probe=None,
) -> dict[str, Any]:
    """Run an authorized, defensive LAN scan against validated targets.

    ``offline=True`` performs no network calls and never invokes injected
    probes. Online scans only ever contact validated private/Tailscale/
    loopback addresses. Injectable probes make tests deterministic; default
    probes use bounded-timeout socket/ssl connections.
    """
    offline_bool = bool(offline)
    raw_targets = targets if isinstance(targets, (list, tuple)) else [targets]
    flat_targets: list[Any] = []
    for item in raw_targets:
        if item is None:
            continue
        if isinstance(item, str):
            flat_targets.extend(part.strip() for part in item.split(",")
                                if part.strip())
        elif isinstance(item, (list, tuple)):
            flat_targets.extend(item)
        else:
            flat_targets.append(item)
    # Preserve target validation errors as refused reports.
    try:
        scope = validate_lan_targets(flat_targets, confirm_scope=confirm_scope)
    except SecurityScopeError as exc:
        return _refused_lan_report(
            str(exc), offline=offline_bool, targets=[str(t) for t in flat_targets])

    if offline_bool:
        report = _base_lan_report(offline=True, scope=scope)
        evidence = ("offline=True: authorized LAN scan skipped; no sockets, "
                    "DNS lookups or probes were invoked (network_calls=0)")
        report["findings"] = [
            _make_finding(
                "lan_scan_offline", "info", "scope",
                "LAN scan skipped in offline mode",
                evidence,
                "Re-run without offline mode only after confirming the "
                "private/Tailscale target scope.",
                evidence=evidence, status="skipped", risk_kind="offline"),
        ]
        report["checks"] = [
            _check("scope_validation", "ok",
                   f"validated {len(scope)} LAN target(s): " + ", ".join(scope)),
            _check("lan_scan", "skipped", evidence),
        ]
        report["summary"] = _summary(report["findings"], report["checks"])
        _remember_latest_report(report)
        return report

    try:
        expanded = _expand_targets(scope)
    except SecurityScopeError as exc:
        return _refused_lan_report(
            str(exc), offline=False, targets=[str(t) for t in flat_targets])
    except Exception as exc:
        report = _base_lan_report(offline=False, scope=scope)
        report["ok"] = False
        report["error"] = f"target expansion failed: {type(exc).__name__}: {exc}"
        return report

    port_list = _normalize_ports(ports)
    try:
        timeout_val = max(0.05, float(timeout))
    except (TypeError, ValueError):
        timeout_val = 1.0
    network_calls = 0
    findings: list[dict[str, Any]] = []
    checks: list[dict[str, str]] = []
    hosts_out: list[dict[str, Any]] = []
    probe_errors: list[str] = []

    def _call(fn, *args):
        nonlocal network_calls
        network_calls += 1
        try:
            return fn(*args)
        except Exception as exc:
            probe_errors.append(f"{type(exc).__name__}: {exc}")
            return None

    for entry in expanded:
        display_host = str(entry.get("host") or entry.get("scope_target") or "")
        kind = str(entry.get("kind") or "")
        addresses: list[str]
        if entry.get("is_hostname"):
            if probe is not None or tls_probe is not None or banner_probe is not None \
                    or http_probe is not None:
                # Injected probes are deterministic and own any host naming;
                # still resolve/validate ts.net hosts when a real hostname is
                # supplied so scope is enforced consistently.
                if display_host.strip().lower().endswith(".ts.net"):
                    if entry.get("contact") is None:
                        network_calls += 1
                    resolved, err = _resolve_target_addresses(
                        display_host, timeout=timeout_val)
                    if err:
                        checks.append(_check(
                            "host_resolution", "warning", err))
                        evidence = err
                        findings.append(_make_finding(
                            "lan_resolution_refused", "medium", "scope",
                            f"Refused host resolution: {display_host}",
                            evidence,
                            "Use a confirmed Tailscale 100.64.0.0/10 address "
                            "or a *.ts.net name whose DNS resolves only to "
                            "private/Tailscale addresses.",
                            evidence=evidence, status="warning",
                            risk_kind="resolution_refused", host=display_host))
                        continue
                    addresses = resolved
                else:
                    addresses = ["127.0.0.1"]
            else:
                network_calls += 1
                addresses, err = _resolve_target_addresses(
                    display_host, timeout=timeout_val)
                if err:
                    checks.append(_check("host_resolution", "warning", err))
                    findings.append(_make_finding(
                        "lan_resolution_refused", "medium", "scope",
                        f"Refused host resolution: {display_host}",
                        err,
                        "Use a confirmed private/Tailscale IP or a *.ts.net "
                        "name that resolves only to private/Tailscale "
                        "addresses.",
                        evidence=err, status="warning",
                        risk_kind="resolution_refused", host=display_host))
                    continue
        else:
            addresses = [str(entry.get("contact") or display_host)]
            # Defensive re-check: never hand a non-private address to a probe.
            clean = addresses[0].strip().strip("[]").split("%", 1)[0]
            try:
                ip = ipaddress.ip_address(clean)
            except ValueError:
                checks.append(_check(
                    "scope_validation", "error",
                    f"refusing invalid resolved target {addresses[0]!r}"))
                continue
            if not security_mode._classify_ip(ip):
                checks.append(_check(
                    "scope_validation", "error",
                    f"refusing non-private/public address {addresses[0]!r}"))
                continue

        contact = addresses[0]
        host_entry: dict[str, Any] = {
            "host": display_host,
            "address": contact,
            "address_kind": kind or security_mode._classify_ip(
                ipaddress.ip_address(contact)),
            "ports": [],
            "services": [],
            "banners": {},
            "tls": {},
        }
        host_findings_before = len(findings)

        # Port discovery ---------------------------------------------------
        open_ports: list[int] = []
        port_info: dict[int, Any] = {}
        if callable(probe):
            for port in port_list:
                res = _call(probe, display_host, port)
                if isinstance(res, (list, tuple, set)):
                    for item in res:
                        if isinstance(item, int):
                            open_ports.append(int(item))
                        elif isinstance(item, dict) and item.get("port"):
                            open_ports.append(int(item["port"]))
                        elif isinstance(item, str) and item.isdigit():
                            open_ports.append(int(item))
                    break
                if isinstance(res, dict):
                    if "ports" in res and isinstance(
                            res.get("ports"), (list, tuple, set)):
                        for item in res["ports"]:
                            try:
                                open_ports.append(int(item))
                            except (TypeError, ValueError):
                                pass
                        break
                    is_open = bool(res.get("open", True))
                    if is_open:
                        p = int(res.get("port") or port)
                        open_ports.append(p)
                        port_info[p] = res
                elif isinstance(res, bool):
                    if res:
                        open_ports.append(port)
                elif isinstance(res, int):
                    if res > 1:
                        open_ports.append(res)
                    elif res == 1:
                        open_ports.append(port)
                elif isinstance(res, str):
                    if res.strip():
                        open_ports.append(port)
                        port_info[port] = {"open": True, "banner": res.strip()}
                elif res:
                    open_ports.append(port)
        else:
            for port in port_list:
                if _call(_default_port_probe, contact, port, timeout_val):
                    open_ports.append(port)

        open_ports = sorted({int(p) for p in open_ports
                             if 1 <= int(p) <= 65535})
        host_entry["ports"] = open_ports

        for port in open_ports:
            service = _service_label(port)
            host_entry["services"].append({
                "port": port,
                "name": service,
                "service": service,
                "protocol": "tcp",
            })

        # Banner collection ------------------------------------------------
        for port in open_ports:
            banner = ""
            if callable(banner_probe):
                res = _call(banner_probe, display_host, port)
                if isinstance(res, dict):
                    banner = str(res.get("banner") or res.get("text") or "")
                elif res is not None:
                    banner = str(res)
            else:
                banner = _call(_default_banner_probe, contact, port, timeout_val)
            banner = banner.strip()
            if not banner and isinstance(port_info.get(port), dict):
                banner = str(port_info[port].get("banner") or "").strip()
            if banner:
                host_entry["banners"][str(port)] = banner

        # Port/service findings -------------------------------------------
        for port in open_ports:
            service = _service_label(port)
            banner = str(host_entry["banners"].get(str(port)) or "")
            evidence = f"{display_host}:{port}/tcp open ({service})"
            if banner:
                evidence += f"; banner={banner[:160]}"
            if port in _SENSITIVE_PORTS:
                findings.append(_make_finding(
                    "lan_exposed_sensitive_service", "high", "network",
                    f"Sensitive service port open: {_SENSITIVE_PORTS[port]} "
                    f"on {display_host}:{port}",
                    f"Port {port}/tcp is open on {display_host} ({service}). "
                    f"Evidence: {evidence}",
                    "Bind the service to loopback, restrict it with a host "
                    "firewall to trusted peers, or disable it if not needed.",
                    evidence=evidence, status="warning",
                    risk_kind="sensitive_service", host=display_host, port=port))
            elif port in _LLM_SERVICES:
                llm_name = _LLM_SERVICES[port][0]
                findings.append(_make_finding(
                    "lan_local_llm_exposed", "high", "llm",
                    f"Local LLM endpoint exposed: {llm_name} on "
                    f"{display_host}:{port}",
                    f"Open local LLM port {port}/tcp ({llm_name}) observed on "
                    f"{display_host}. Evidence: {evidence}",
                    "Bind the local LLM endpoint to 127.0.0.1 and require "
                    "authentication or a Tailscale-only ACL before exposing it.",
                    evidence=evidence, status="warning",
                    risk_kind="unauthenticated_llm", host=display_host,
                    port=port))
            else:
                findings.append(_make_finding(
                    "lan_open_port", "info", "network",
                    f"Open TCP port: {display_host}:{port} ({service})",
                    f"TCP port {port} is open on {display_host}. "
                    f"Evidence: {evidence}",
                    "Confirm this service is intended to be reachable; bind to "
                    "loopback or firewall it if LAN access is unnecessary.",
                    evidence=evidence, status="ok",
                    risk_kind="open_port", host=display_host, port=port))

        # TLS certificate hygiene -----------------------------------------
        for port in open_ports:
            cert = None
            if callable(tls_probe):
                res = _call(tls_probe, display_host, port)
                if isinstance(res, dict):
                    cert = res
            else:
                res = _call(_default_tls_probe, contact, port, timeout_val)
                if isinstance(res, dict):
                    cert = res
            if not isinstance(cert, dict):
                continue
            cert_norm = dict(cert)
            host_entry["tls"][str(port)] = cert_norm
            protocol = str(cert_norm.get("protocol") or "")
            fingerprint = str(cert_norm.get("fingerprint") or "")
            not_after = str(cert_norm.get("not_after")
                            or cert_norm.get("notAfter") or "")
            expired = cert_norm.get("expired")
            if expired is None and not_after:
                try:
                    expired = ssl.cert_time_to_seconds(not_after) < time.time()
                except (ValueError, OSError):
                    expired = False
            if expired:
                evidence = (f"{display_host}:{port} TLS certificate expired: "
                            f"not_after={not_after or 'unknown'}")
                if fingerprint:
                    evidence += f"; sha256={fingerprint[:16]}"
                findings.append(_make_finding(
                    "lan_tls_expired", "high", "tls",
                    f"Expired TLS certificate on {display_host}:{port}",
                    evidence,
                    "Renew the certificate and reload the service; verify the "
                    "renewed chain and expiry from a client.",
                    evidence=evidence, status="warning",
                    risk_kind="tls_expired", host=display_host, port=port))
            if cert_norm.get("self_signed"):
                subject = str(cert_norm.get("subject") or "")
                issuer = str(cert_norm.get("issuer") or "")
                evidence = (f"{display_host}:{port} self-signed certificate: "
                            f"subject={subject or 'unknown'}; "
                            f"issuer={issuer or 'unknown'}")
                if fingerprint:
                    evidence += f"; sha256={fingerprint[:16]}"
                findings.append(_make_finding(
                    "lan_tls_self_signed", "medium", "tls",
                    f"Self-signed TLS certificate on {display_host}:{port}",
                    evidence,
                    "Replace the self-signed certificate with one from a "
                    "trusted local CA (for example mkcert/Tailscale cert) or "
                    "keep the service loopback-only.",
                    evidence=evidence, status="warning",
                    risk_kind="tls_self_signed", host=display_host, port=port))
            if _is_weak_protocol(protocol):
                cipher = str(cert_norm.get("cipher") or "")
                evidence = (f"{display_host}:{port} weak TLS protocol "
                            f"{protocol} negotiated"
                            + (f"; cipher={cipher}" if cipher else ""))
                findings.append(_make_finding(
                    "lan_tls_weak_protocol", "high", "tls",
                    f"Weak TLS protocol on {display_host}:{port} "
                    f"({protocol})",
                    evidence,
                    "Require TLS 1.2 or TLS 1.3 in the service configuration "
                    "and remove legacy protocol/cipher support.",
                    evidence=evidence, status="warning",
                    risk_kind="tls_weak_protocol", host=display_host,
                    port=port))

        # HTTP / unauthenticated admin or LLM endpoint checks --------------
        for port in open_ports:
            if port not in _HTTP_PORTS and port not in _LLM_SERVICES \
                    and port not in _ADMIN_HTTP_PORTS:
                continue
            scheme = "https" if port in _TLS_PORTS and port in {
                443, 8443, 9443, 4443, 6443} else "http"
            if callable(http_probe):
                res = _call(http_probe, display_host, port, scheme)
            else:
                res = _call(_default_http_probe, contact, port, scheme,
                            timeout_val)
            if not isinstance(res, dict):
                continue
            try:
                status_code = int(res.get("status") or 0)
            except (TypeError, ValueError):
                status_code = 0
            unauth = res.get("unauthenticated")
            if unauth is None:
                unauth = 200 <= status_code < 300
            unauth_bool = bool(unauth)
            body_preview = str(res.get("body_preview") or "").strip()
            if not unauth_bool:
                continue
            preview_short = body_preview[:160]
            if port in _LLM_SERVICES:
                llm_name = _LLM_SERVICES[port][0]
                evidence = (f"{display_host}:{port} {scheme} HTTP "
                            f"{status_code} without authentication "
                            f"({llm_name})")
                if preview_short:
                    evidence += f"; body_preview={preview_short}"
                findings.append(_make_finding(
                    "lan_unauthenticated_llm", "high", "llm",
                    f"Unauthenticated {llm_name} endpoint on "
                    f"{display_host}:{port}",
                    evidence,
                    "Bind the local LLM endpoint to 127.0.0.1, enable API-key "
                    "auth if supported, or restrict access with a firewall/"
                    "Tailscale ACL.",
                    evidence=evidence, status="warning",
                    risk_kind="unauthenticated_llm", host=display_host,
                    port=port))
            elif port in _ADMIN_HTTP_PORTS:
                evidence = (f"{display_host}:{port} {scheme} HTTP "
                            f"{status_code} without authentication")
                if preview_short:
                    evidence += f"; body_preview={preview_short}"
                findings.append(_make_finding(
                    "lan_unauthenticated_admin", "high", "web",
                    f"Unauthenticated admin/dev HTTP endpoint on "
                    f"{display_host}:{port}",
                    evidence,
                    "Require authentication, bind the admin/dev UI to "
                    "loopback, or block the port with a host firewall.",
                    evidence=evidence, status="warning",
                    risk_kind="unauthenticated_admin", host=display_host,
                    port=port))

        host_entry["service_findings"] = max(
            0, len(findings) - host_findings_before)
        hosts_out.append(host_entry)

    open_total = sum(len(h.get("ports") or []) for h in hosts_out)
    tls_count = sum(len(h.get("tls") or {}) for h in hosts_out)
    checks.insert(0, _check(
        "scope_validation", "ok",
        f"validated {len(scope)} LAN target(s): " + ", ".join(scope)))
    checks.append(_check(
        "port_scan",
        "warning" if open_total else "ok",
        f"Contacted {len(hosts_out)} host(s) within confirmed scope; "
        f"observed {open_total} open TCP port(s); network_calls="
        f"{network_calls}."))
    checks.append(_check(
        "tls_hygiene",
        "warning" if any(f.get("category") == "tls" for f in findings) else "ok",
        f"Inspected {tls_count} TLS endpoint(s); flagged expired, "
        "self-signed and weak-protocol certificates when observed."))
    http_checked = sum(1 for h in hosts_out for p in h.get("ports") or []
                       if p in _HTTP_PORTS or p in _LLM_SERVICES
                       or p in _ADMIN_HTTP_PORTS)
    checks.append(_check(
        "http_exposure",
        "warning" if any(f.get("id") in (
            "lan_unauthenticated_llm", "lan_unauthenticated_admin")
            for f in findings) else "ok",
        f"Probed {http_checked} HTTP/LLM/admin endpoint candidate port(s) "
        "for unauthenticated access."))
    if probe_errors:
        checks.append(_check(
            "probe_errors", "warning",
            f"{len(probe_errors)} probe call(s) failed cleanly: "
            + "; ".join(probe_errors[:4])))

    report = _base_lan_report(offline=False, scope=scope)
    report["hosts"] = hosts_out
    report["findings"] = findings
    report["checks"] = checks
    report["network_calls"] = network_calls
    report["summary"] = _summary(findings, checks)
    _remember_latest_report(report)
    return report


# ---------------------------------------------------------------------------
# 0o600 baseline persistence and diffing
# ---------------------------------------------------------------------------

def default_baseline_path() -> Path:
    """Default LAN baseline path under ``~/.config/pedacito/``."""
    return Path.home() / ".config" / "pedacito" / "security-lan-baseline.json"


def _write_private_text(path: Path, text: str) -> None:
    """Atomically write ``text`` to ``path`` with strict 0o600 permissions."""
    target = Path(path).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.parent / (
        f".{target.name}.{os.getpid()}.{os.urandom(8).hex()}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    fd = os.open(tmp_path, flags, 0o600)
    try:
        try:
            os.fchmod(fd, 0o600)
        except (AttributeError, OSError):
            os.chmod(tmp_path, 0o600)
        with os.fdopen(fd, "wb") as handle:
            fd = -1
            handle.write(text.encode("utf-8"))
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass
        os.chmod(tmp_path, 0o600)
        fileio._os_replace(tmp_path, target)
        os.chmod(target, 0o600)
    except Exception:
        if fd != -1:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def save_baseline(report: dict, path=None) -> str:
    """Persist a LAN scan report as a baseline with strict 0o600 mode."""
    target = Path(path).expanduser() if path is not None else default_baseline_path()
    payload = report if isinstance(report, dict) else {"report": report}
    text = json.dumps(payload, ensure_ascii=False, indent=2, default=str) + "\n"
    _write_private_text(target, text)
    try:
        os.chmod(target, 0o600)
    except OSError:
        pass
    return str(target)


def load_baseline(path=None) -> dict | None:
    """Load a saved LAN baseline report, or ``None`` when missing/invalid."""
    target = Path(path).expanduser() if path is not None else default_baseline_path()
    try:
        raw = target.read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def _hosts_map(report) -> dict[str, dict]:
    out: dict[str, dict] = {}
    if not isinstance(report, dict):
        return out
    hosts = report.get("hosts")
    if not isinstance(hosts, (list, tuple)):
        return out
    for item in hosts:
        if not isinstance(item, dict):
            continue
        key = str(item.get("host") or item.get("address") or "")
        if key:
            out[key] = item
    return out


def _ports_of(host: dict) -> set[int]:
    ports = host.get("ports") if isinstance(host, dict) else None
    out: set[int] = set()
    if isinstance(ports, (list, tuple, set)):
        for p in ports:
            try:
                out.add(int(p))
            except (TypeError, ValueError):
                continue
    elif isinstance(ports, dict):
        for p in ports:
            try:
                out.add(int(p))
            except (TypeError, ValueError):
                continue
    return out


def _tls_map(host: dict) -> dict[int, dict]:
    out: dict[int, dict] = {}
    tls = host.get("tls") if isinstance(host, dict) else None
    if isinstance(tls, dict):
        if any(k in tls for k in (
                "subject", "issuer", "not_after", "expired",
                "self_signed", "fingerprint", "protocol")):
            out[0] = tls
        else:
            for key, val in tls.items():
                if not isinstance(val, dict):
                    continue
                try:
                    port = int(key)
                except (TypeError, ValueError):
                    port = int(val.get("port") or 0)
                out[port] = val
    elif isinstance(tls, list):
        for item in tls:
            if not isinstance(item, dict):
                continue
            try:
                port = int(item.get("port") or 0)
            except (TypeError, ValueError):
                port = 0
            out[port] = item
    return out


_TLS_COMPARE_FIELDS = (
    "expired", "self_signed", "fingerprint", "not_after", "notAfter",
    "protocol", "cipher", "subject", "issuer",
)


def _cert_changes(old_cert: dict, new_cert: dict) -> dict[str, dict]:
    changes: dict[str, dict] = {}
    fields = list(_TLS_COMPARE_FIELDS)
    for extra in set(old_cert) | set(new_cert):
        if extra not in fields and extra != "port":
            fields.append(str(extra))
    for field in fields:
        old_val = old_cert.get(field)
        new_val = new_cert.get(field)
        if old_val != new_val:
            changes[field] = {"old": old_val, "new": new_val}
    return changes


def _finding_identity(finding) -> tuple:
    if not isinstance(finding, dict):
        return ("", "", str(finding or ""), "")
    ident = (finding.get("id") or finding.get("finding_id")
             or finding.get("title") or "")
    return (
        str(ident),
        str(finding.get("category") or ""),
        str(finding.get("title") or ""),
        str(finding.get("detail") or ""),
    )


def diff_baselines(old, new) -> dict[str, list]:
    """Compute a structured "what changed on my LAN" diff.

    Catches new/removed hosts, newly opened/closed ports, certificate changes
    (expired/self-signed/fingerprint/not_after/protocol/cipher changes) and
    new/resolved findings, plus unchanged findings.
    """
    old_report = old if isinstance(old, dict) else {}
    new_report = new if isinstance(new, dict) else {}
    old_hosts = _hosts_map(old_report)
    new_hosts_map = _hosts_map(new_report)

    new_host_entries = [
        copy.deepcopy(new_hosts_map[h])
        for h in new_hosts_map if h not in old_hosts
    ]
    removed_host_entries = [
        copy.deepcopy(old_hosts[h])
        for h in old_hosts if h not in new_hosts_map
    ]

    newly_opened_ports: list[dict] = []
    closed_ports: list[dict] = []
    for host_key, new_host in new_hosts_map.items():
        old_ports = _ports_of(old_hosts[host_key]) if host_key in old_hosts else set()
        new_ports = _ports_of(new_host)
        for port in sorted(new_ports - old_ports):
            newly_opened_ports.append({
                "host": host_key,
                "port": port,
                "service": _service_label(port),
            })
    for host_key, old_host in old_hosts.items():
        if host_key not in new_hosts_map:
            continue
        old_ports = _ports_of(old_host)
        new_ports = _ports_of(new_hosts_map[host_key])
        for port in sorted(old_ports - new_ports):
            closed_ports.append({
                "host": host_key,
                "port": port,
                "service": _service_label(port),
            })

    changed_certs: list[dict] = []
    for host_key in new_hosts_map:
        if host_key not in old_hosts:
            continue
        old_tls = _tls_map(old_hosts[host_key])
        new_tls = _tls_map(new_hosts_map[host_key])
        for port in sorted(set(old_tls) | set(new_tls)):
            old_cert = old_tls.get(port)
            new_cert = new_tls.get(port)
            if old_cert is None and new_cert is None:
                continue
            if old_cert is None or new_cert is None:
                changed_certs.append({
                    "host": host_key,
                    "port": port,
                    "changes": {
                        "presence": {"old": old_cert, "new": new_cert},
                    },
                    "old": copy.deepcopy(old_cert),
                    "new": copy.deepcopy(new_cert),
                })
                continue
            changes = _cert_changes(old_cert, new_cert)
            if changes:
                changed_certs.append({
                    "host": host_key,
                    "port": port,
                    "changes": changes,
                    "fields": sorted(changes),
                    "old": copy.deepcopy(old_cert),
                    "new": copy.deepcopy(new_cert),
                })

    old_findings = old_report.get("findings")
    new_findings = new_report.get("findings")
    old_findings = old_findings if isinstance(old_findings, (list, tuple)) else []
    new_findings = new_findings if isinstance(new_findings, (list, tuple)) else []

    # Multiset-aware matching for duplicate identities.
    old_pool: dict[tuple, int] = {}
    for item in old_findings:
        key = _finding_identity(item)
        old_pool[key] = old_pool.get(key, 0) + 1
    new_pool: dict[tuple, int] = {}
    for item in new_findings:
        key = _finding_identity(item)
        new_pool[key] = new_pool.get(key, 0) + 1

    added_findings: list[dict] = []
    unchanged_findings: list[dict] = []
    seen_new_for_old: dict[tuple, int] = {}
    for item in new_findings:
        if not isinstance(item, dict):
            item = {"title": str(item)}
        key = _finding_identity(item)
        used = seen_new_for_old.get(key, 0)
        old_count = old_pool.get(key, 0)
        if used < old_count:
            unchanged_findings.append(copy.deepcopy(item))
            seen_new_for_old[key] = used + 1
        else:
            added_findings.append(copy.deepcopy(item))
    # `old_pool` counts that are not matched by new entries are resolved.
    matched_old: dict[tuple, int] = {}
    for item in new_findings:
        key = _finding_identity(item)
        if matched_old.get(key, 0) < old_pool.get(key, 0):
            matched_old[key] = matched_old.get(key, 0) + 1
    resolved_findings: list[dict] = []
    remaining_new = dict(matched_old)
    for item in old_findings:
        key = _finding_identity(item)
        if remaining_new.get(key, 0) > 0:
            remaining_new[key] -= 1
            continue
        if not isinstance(item, dict):
            item = {"title": str(item)}
        resolved_findings.append(copy.deepcopy(item))

    return {
        "new_hosts": new_host_entries,
        "removed_hosts": removed_host_entries,
        "newly_opened_ports": newly_opened_ports,
        "closed_ports": closed_ports,
        "changed_certs": changed_certs,
        "new_findings": added_findings,
        "resolved_findings": resolved_findings,
        "unchanged": unchanged_findings,
    }


def compute_diff(old, new) -> dict[str, list]:
    """Alias for :func:`diff_baselines`."""
    return diff_baselines(old, new)


def scan_and_diff(
    targets,
    confirm_scope: bool = False,
    *,
    baseline_path=None,
    path=None,
    baseline=None,
    save: bool = True,
    **scan_kwargs,
) -> dict[str, Any]:
    """Convenience helper: scan, diff against the saved baseline, save new.

    Returns ``{"report": ..., "diff": ..., "baseline_path": ...,
    "saved": bool, "first_scan": bool}``. A refused report is not saved.
    """
    target_path = baseline_path if baseline_path is not None else path
    old = baseline if isinstance(baseline, dict) else load_baseline(target_path)
    report = scan_lan(
        targets, confirm_scope=confirm_scope, **scan_kwargs)
    diff = diff_baselines(old or {}, report)
    saved = False
    saved_path = ""
    if save and report.get("ok") and not report.get("refused"):
        saved_path = save_baseline(report, target_path)
        saved = True
    elif target_path is not None:
        saved_path = str(target_path)
    else:
        saved_path = str(default_baseline_path())
    return {
        "ok": bool(report.get("ok")),
        "report": report,
        "diff": diff,
        "baseline_path": saved_path,
        "saved": saved,
        "first_scan": old is None,
    }


# ---------------------------------------------------------------------------
# Redaction, export, hosted review
# ---------------------------------------------------------------------------

_IPV4_RX = re.compile(
    r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?!\w)(?!\.\w)")
_IPV6_SCOPE_RX = r"%(?:[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*)"
_IPV6_ADDR_RX = (
    r"(?:[0-9A-Fa-f]{0,4}:){2,7}[0-9A-Fa-f]{0,4}"
    r"(?:" + _IPV6_SCOPE_RX + r")?"
)
_IPV6_CANDIDATE_RX = re.compile(
    r"\[" + _IPV6_ADDR_RX + r"\]"
    r"|(?<![\w:])" + _IPV6_ADDR_RX + r"(?!\w)(?!:[0-9A-Fa-f])")
_HOSTNAME_RX = re.compile(
    r"(?<![A-Za-z0-9.-])(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+"
    r"[A-Za-z]{2,63}(?![A-Za-z0-9_-])(?!\.[A-Za-z0-9_-])")
_BEARER_RX = re.compile(
    r"(?i)\b(Bearer)\s+[A-Za-z0-9._~+/=-]{6,}")
_API_KEY_RX = re.compile(
    r"(?i)\b(api[_-]?key|x-api-key|access[_-]?token|auth[_-]?token|token|"
    r"password|passwd|pwd|secret)\b(\s*[:=]\s*)([\"']?)"
    r"([^\s\"',;&]{3,})")
_URL_CRED_RX = re.compile(
    r"(?i)([a-z][a-z0-9+.-]*://)([^/\s:@]+):([^/\s@]+)@")


def _is_redactable_ip(value: str) -> bool:
    text = str(value or "").strip().strip("[]").split("%", 1)[0]
    try:
        ip = ipaddress.ip_address(text)
    except ValueError:
        return False
    if security_mode._classify_ip(ip):
        return True
    return bool(ip.is_private or ip.is_loopback or ip.is_link_local
                or ip.is_unspecified)


def _iter_strings(obj, *, include_keys: bool = False):
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for key, val in obj.items():
            if include_keys and isinstance(key, str):
                yield key
            yield from _iter_strings(val, include_keys=include_keys)
    elif isinstance(obj, (list, tuple, set)):
        for item in obj:
            yield from _iter_strings(item, include_keys=include_keys)


def _normalize_ip_token(token: str) -> str:
    text = str(token or "").strip()
    if "/" in text:
        return text
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    return text.split("%", 1)[0]


def _collect_redaction_maps(report) -> tuple[dict[str, str], dict[str, str]]:
    ip_tokens: set[str] = set()
    host_tokens: set[str] = set()

    # Explicit structural host/scope/address fields first.
    if isinstance(report, dict):
        scope = report.get("scope")
        if isinstance(scope, (list, tuple)):
            for item in scope:
                token = str(item or "").strip()
                if not token:
                    continue
                core = token.split("/", 1)[0] if "/" in token else token
                try:
                    ipaddress.ip_address(core.strip("[]").split("%", 1)[0])
                    ip_tokens.add(_normalize_ip_token(token))
                except ValueError:
                    host_tokens.add(token)
        hosts = report.get("hosts")
        if isinstance(hosts, (list, tuple)):
            for host in hosts:
                if not isinstance(host, dict):
                    continue
                for field in ("host", "address"):
                    token = str(host.get(field) or "").strip()
                    if not token:
                        continue
                    if _is_ip(token):
                        if _is_redactable_ip(token):
                            ip_tokens.add(_normalize_ip_token(token))
                    else:
                        host_tokens.add(token)

    for text in _iter_strings(report, include_keys=True):
        for match in _IPV4_RX.findall(text):
            if _is_redactable_ip(match):
                ip_tokens.add(match)
        for match in _IPV6_CANDIDATE_RX.findall(text):
            if _is_redactable_ip(match):
                ip_tokens.add(_normalize_ip_token(match))
        for match in _HOSTNAME_RX.findall(text):
            low = match.strip().lower()
            if low.endswith((".py", ".json", ".txt", ".md", ".toml", ".yml",
                             ".yaml", ".log")):
                continue
            host_tokens.add(match)
        if re.search(r"(?i)(?<![A-Za-z0-9-])localhost(?![A-Za-z0-9-])", text):
            host_tokens.add("localhost")

    ip_map = {token: f"[IP-{i}]"
              for i, token in enumerate(sorted(ip_tokens), start=1)}
    host_map = {token: f"[HOST-{i}]"
                for i, token in enumerate(sorted(host_tokens), start=1)}
    return ip_map, host_map


def _replace_known_tokens(text: str, mapping: dict[str, str]) -> str:
    if not mapping:
        return text
    out = text
    for token in sorted(mapping, key=len, reverse=True):
        replacement = mapping[token]
        if not token:
            continue
        if "/" in token and _is_ip(token.split("/", 1)[0]):
            escaped = re.escape(token)
            pattern = (r"(?<![\w.:-])" + escaped
                       + r"(?![\w-])(?![:.][\w-])")
            out = re.sub(pattern, replacement, out, flags=re.IGNORECASE)
        elif _is_ip(token):
            core = _normalize_ip_token(token)
            try:
                ip = ipaddress.ip_address(core)
            except ValueError:
                ip = None
            if isinstance(ip, ipaddress.IPv4Address):
                escaped = re.escape(core)
                pattern = (r"(?<![\d.])" + escaped
                           + r"(?!\w)(?!\.\w)")
                out = re.sub(pattern, replacement, out)
            elif isinstance(ip, ipaddress.IPv6Address):
                escaped = re.escape(core)
                scope = r"(?:" + _IPV6_SCOPE_RX + r")?"
                pattern = (
                    r"\[" + escaped + scope + r"\]"
                    r"|(?<![\w:])" + escaped + scope
                    + r"(?!\w)(?!:[0-9A-Fa-f])")
                out = re.sub(pattern, replacement, out,
                             flags=re.IGNORECASE)
            else:
                escaped = re.escape(token)
                pattern = (r"(?<![0-9A-Fa-f:.])" + escaped
                           + r"(?![0-9A-Fa-f:.])")
                out = re.sub(pattern, replacement, out)
        else:
            escaped = re.escape(token)
            pattern = (r"(?<![A-Za-z0-9.-])" + escaped
                       + r"(?![A-Za-z0-9_-])(?!\.[A-Za-z0-9_-])")
            out = re.sub(pattern, replacement, out, flags=re.IGNORECASE)
    return out


def _redact_secret_patterns(text: str) -> str:
    if not text:
        return text
    marker = security.REDACTED_SECRET
    out = _BEARER_RX.sub(lambda m: f"{m.group(1)} {marker}", text)
    out = _URL_CRED_RX.sub(
        lambda m: f"{m.group(1)}[REDACTED_CREDENTIALS]@", out)

    def _api_repl(match):
        value = match.group(4)
        if value.startswith(("[", "<", marker)):
            return match.group(0)
        quote = match.group(3)
        return f"{match.group(1)}{match.group(2)}{quote}{marker}"

    out = _API_KEY_RX.sub(_api_repl, out)
    try:
        out = security.redact_secrets_in_text(out)
    except Exception:
        pass
    return out


def _redact_string(text: str, ip_map: dict[str, str],
                   host_map: dict[str, str],
                   extra_secrets: list[str]) -> str:
    out = text
    for secret in sorted(extra_secrets, key=len, reverse=True):
        if secret:
            out = out.replace(secret, security.REDACTED_SECRET)
    out = _replace_known_tokens(out, ip_map)
    out = _replace_known_tokens(out, host_map)
    out = _redact_secret_patterns(out)
    return out


def _redact_object(obj, transform):
    if isinstance(obj, str):
        return transform(obj)
    if isinstance(obj, dict):
        out = {}
        for key, val in obj.items():
            new_key = transform(key) if isinstance(key, str) else key
            out[new_key] = _redact_object(val, transform)
        return out
    if isinstance(obj, list):
        return [_redact_object(item, transform) for item in obj]
    if isinstance(obj, tuple):
        return [_redact_object(item, transform) for item in obj]
    return copy.deepcopy(obj)


def redact_report_for_export(report, *, extra_secrets=None) -> dict:
    """Return a deep-copied report with hostnames, private IPs and secrets
    replaced deterministically in every string field."""
    data = copy.deepcopy(report) if isinstance(report, (dict, list)) else report
    ip_map, host_map = _collect_redaction_maps(data)
    if isinstance(extra_secrets, str):
        secrets_list = [extra_secrets]
    elif extra_secrets:
        secrets_list = [str(s) for s in extra_secrets if str(s)]
    else:
        secrets_list = []

    def _transform(text: str) -> str:
        return _redact_string(text, ip_map, host_map, secrets_list)

    redacted = _redact_object(data, _transform)
    if isinstance(redacted, dict):
        redacted["redaction"] = {
            "applied": True,
            "hosts_replaced": len(host_map),
            "ips_replaced": len(ip_map),
            "secrets_patterns_applied": True,
        }
    return redacted


def export_report(
    report,
    *,
    redacted: bool = True,
    consent: bool = False,
    out_path=None,
    format: str = "json",
    allow_raw: bool = False,
) -> dict[str, Any]:
    """Export a shareable report only with explicit consent and redaction."""
    if not redacted and not allow_raw:
        return {
            "ok": False,
            "refused": True,
            "written": False,
            "error": ("refusing unredacted export: hostnames/IPs/secrets must "
                      "be redacted unless explicit allow_raw=True is set"),
            "network_calls": 0,
        }
    if not consent:
        return {
            "ok": False,
            "refused": True,
            "written": False,
            "error": ("explicit consent=True is required before writing or "
                      "returning a shareable export"),
            "network_calls": 0,
        }
    fmt = str(format or "json").strip().lower()
    if fmt not in ("json", "text", "txt", "md", "markdown"):
        return {
            "ok": False,
            "refused": False,
            "written": False,
            "error": f"unsupported export format: {format!r}",
            "network_calls": 0,
        }
    payload = (redact_report_for_export(report) if redacted
               else copy.deepcopy(report) if isinstance(report, (dict, list))
               else report)
    if fmt == "json":
        content = json.dumps(payload, ensure_ascii=False, indent=2,
                             default=str) + "\n"
    else:
        content = render_lan_text_report(payload)
    written = False
    written_path = ""
    if out_path is not None:
        target = Path(str(out_path)).expanduser()
        try:
            _write_private_text(target, content)
            try:
                os.chmod(target, 0o600)
            except OSError:
                pass
            written = True
            written_path = str(target)
        except OSError as exc:
            return {
                "ok": False,
                "refused": False,
                "written": False,
                "error": f"could not write export: {type(exc).__name__}: {exc}",
                "network_calls": 0,
            }
    return {
        "ok": True,
        "refused": False,
        "written": written,
        "path": written_path or None,
        "content": content,
        "payload": payload,
        "redacted": bool(redacted),
        "format": fmt,
        "consent": True,
        "network_calls": 0,
    }


def prepare_hosted_review_preview(report, *, extra_secrets=None) -> dict:
    """Redacted payload preview that would be shared for hosted review."""
    return redact_report_for_export(report, extra_secrets=extra_secrets)


def request_hosted_review(
    report,
    *,
    consent: bool = False,
    sender=None,
    extra_secrets=None,
) -> dict[str, Any]:
    """Optionally send the redacted preview via a caller-supplied sender.

    Never auto-sends: without consent this returns a refusal with
    ``network_calls == 0`` and never invokes ``sender``. With consent but no
    callable sender it honestly refuses. No hosted service client is built in.
    """
    if not consent:
        return {
            "ok": False,
            "refused": True,
            "sent": False,
            "network_calls": 0,
        }
    preview = prepare_hosted_review_preview(
        report, extra_secrets=extra_secrets)
    if not callable(sender):
        return {
            "ok": False,
            "refused": True,
            "sent": False,
            "network_calls": 0,
            "error": ("no hosted sender configured: hosted review is not "
                      "implemented by default; review the redacted preview "
                      "and supply a sender explicitly"),
            "preview": preview,
        }
    try:
        response = sender(preview)
    except Exception as exc:
        return {
            "ok": False,
            "refused": False,
            "sent": False,
            "network_calls": 1,
            "error": f"sender failed: {type(exc).__name__}: {exc}",
            "preview": preview,
        }
    return {
        "ok": True,
        "refused": False,
        "sent": True,
        "network_calls": 1,
        "preview": preview,
        "response": response,
    }


# ---------------------------------------------------------------------------
# Safe remediation (preview-only; never mutates host/config automatically)
# ---------------------------------------------------------------------------

_BACKTICK_CMD_RX = re.compile(r"`([^`]+)`")


def build_remediation_plan(report) -> list[dict[str, Any]]:
    """Build manual/explicitly-approved remediation actions from findings."""
    actions: list[dict[str, Any]] = []
    if not isinstance(report, dict):
        return actions
    findings = report.get("findings")
    if not isinstance(findings, (list, tuple)):
        return actions
    for index, finding in enumerate(findings):
        if not isinstance(finding, dict):
            continue
        finding_id = str(
            finding.get("id") or finding.get("finding_id")
            or f"finding-{index + 1}")
        severity = str(finding.get("severity") or "info").strip().lower()
        if severity not in SEVERITY_ORDER:
            severity = "info"
        title = str(finding.get("title") or finding_id)
        detail = str(finding.get("detail") or "")
        remediation = str(finding.get("remediation") or "").strip()
        evidence = str(finding.get("evidence") or "")
        if remediation:
            manual_steps = [part.strip() for part in remediation.splitlines()
                            if part.strip()] or [remediation]
        else:
            manual_steps = [
                "Review the finding evidence and apply the hardening "
                "manually."]
        commands = _BACKTICK_CMD_RX.findall(remediation)
        command_preview = commands[0] if commands else (
            f"manual review required for {finding_id}")
        description = detail or evidence or title
        action_id = f"remediate-{finding_id}-{index + 1}"
        actions.append({
            "id": action_id,
            "finding_id": finding_id,
            "severity": severity,
            "severity_label": security_mode.severity_label(severity),
            "title": title,
            "description": description,
            "manual_steps": manual_steps,
            "command_preview": command_preview,
            "evidence": evidence,
            "requires_consent": True,
            "applied": False,
        })
    return actions


def apply_remediation(
    actions,
    *,
    consent: bool = False,
    executor=None,
    action_ids=None,
) -> dict[str, Any]:
    """Apply explicitly consented remediation actions via a caller executor.

    Without ``consent=True`` this always refuses with zero execution and no
    mutation. With consent but no callable executor it returns a preview-only
    unapplied result. Only explicitly listed ``action_ids`` are ever passed
    to ``executor``.
    """
    if not consent:
        return {
            "ok": False,
            "refused": True,
            "applied": [],
            "mutated": False,
        }
    items = [copy.deepcopy(a) for a in (actions or []) if isinstance(a, dict)]
    if not callable(executor):
        return {
            "ok": True,
            "refused": False,
            "applied": [],
            "mutated": False,
            "preview_only": True,
            "preview": items,
            "network_calls": 0,
        }
    if action_ids is None:
        wanted: set[str] = set()
    elif isinstance(action_ids, str):
        wanted = {action_ids}
    else:
        try:
            wanted = {str(item) for item in action_ids}
        except TypeError:
            wanted = {str(action_ids)}
    selected = [item for item in items
                if str(item.get("id") or "") in wanted]
    applied: list[str] = []
    results: list[dict[str, Any]] = []
    for action in selected:
        action_id = str(action.get("id") or "")
        try:
            result = executor(copy.deepcopy(action))
        except Exception as exc:
            results.append({
                "id": action_id,
                "ok": False,
                "error": f"{type(exc).__name__}: {exc}",
            })
            continue
        if isinstance(result, dict) and result.get("ok") is False:
            results.append({"id": action_id, "ok": False, "result": result})
            continue
        applied.append(action_id)
        results.append({"id": action_id, "ok": True, "result": result})
    return {
        "ok": True,
        "refused": False,
        "applied": applied,
        "mutated": bool(applied),
        "results": results,
        "network_calls": 0,
    }


# ---------------------------------------------------------------------------
# Text renderers
# ---------------------------------------------------------------------------

def render_lan_text_report(report, lang: str = "en") -> str:
    """Render a LAN scan report as readable severity-ranked text."""
    if not isinstance(report, dict):
        return str(report)
    es = str(lang).lower().startswith("es")
    lines: list[str] = []
    lines.append("Pedacito Security Mode — authorized LAN scan")
    if report.get("refused"):
        lines.append(f"REFUSED: {report.get('error') or 'scope not authorized'}")
    elif report.get("error"):
        lines.append(f"ERROR: {report.get('error')}")
    lines.append(
        f"Mode: {report.get('mode', 'lan')} · "
        f"Offline: {bool(report.get('offline', False))} · "
        f"Network calls: {int(report.get('network_calls', 0) or 0)}")
    scope = report.get("scope") or []
    if scope:
        lines.append("Scope: " + ", ".join(str(s) for s in scope))
    if report.get("generated_at"):
        lines.append(f"Generated: {report.get('generated_at')}")
    summary = report.get("summary") or {}
    lines.append(
        "Summary: critical={} high={} medium={} low={} info={} total={} "
        "skipped={}".format(
            summary.get("critical", 0), summary.get("high", 0),
            summary.get("medium", 0), summary.get("low", 0),
            summary.get("info", 0), summary.get("total", 0),
            summary.get("skipped", 0)))
    hosts = report.get("hosts") or []
    lines.append(f"Hosts ({len(hosts)}):")
    if not hosts:
        lines.append("  none")
    for host in hosts:
        if not isinstance(host, dict):
            lines.append(f"  - {host}")
            continue
        ports = host.get("ports") or []
        lines.append(
            f"  - {host.get('host', '')} ({host.get('address_kind', '')}) "
            f"ports={ports or 'none'}")
        banners = host.get("banners") or {}
        if isinstance(banners, dict):
            for port, banner in banners.items():
                lines.append(f"      banner {port}: {banner}")
        tls = host.get("tls") or {}
        if isinstance(tls, dict):
            for port, cert in tls.items():
                if not isinstance(cert, dict):
                    continue
                flags = []
                if cert.get("expired"):
                    flags.append("expired")
                if cert.get("self_signed"):
                    flags.append("self-signed")
                lines.append(
                    f"      tls {port}: protocol={cert.get('protocol', '')} "
                    f"not_after={cert.get('not_after', '')} "
                    f"flags={','.join(flags) or 'ok'}")
    findings = report.get("findings") or []
    lines.append(f"Findings ({len(findings)}):")
    if not findings:
        lines.append("  none")
    rank = {sev: i for i, sev in enumerate(SEVERITY_ORDER)}

    def _sev_key(item):
        if not isinstance(item, dict):
            return len(SEVERITY_ORDER)
        return rank.get(str(item.get("severity") or "info").lower(),
                        len(SEVERITY_ORDER))

    for item in sorted(findings, key=_sev_key):
        if not isinstance(item, dict):
            lines.append(f"  - {item}")
            continue
        sev = str(item.get("severity") or "info").lower()
        label = security_mode.severity_label(sev)
        lines.append(
            f"  [{label}] {item.get('title', '')} "
            f"[{item.get('category', '')}] ({item.get('status', '')})")
        if item.get("evidence"):
            lines.append(f"    Evidence: {item.get('evidence')}")
        if item.get("detail"):
            lines.append(f"    {item.get('detail')}")
        explanation = explain_finding(item, "es" if es else "en")
        if explanation:
            prefix = "Riesgo" if es else "Risk"
            lines.append(f"    {prefix}: {explanation}")
        if item.get("remediation"):
            prefix = "Remediación" if es else "Remediation"
            lines.append(f"    {prefix}: {item.get('remediation')}")
    checks = report.get("checks") or []
    lines.append(f"Checks ({len(checks)}):")
    if not checks:
        lines.append("  none")
    for item in checks:
        if not isinstance(item, dict):
            lines.append(f"  - {item}")
            continue
        detail = str(item.get("detail") or "")
        line = f"  - {item.get('name', '')}: {item.get('status', '')}"
        if detail:
            line += f" — {detail}"
        lines.append(line)
    return "\n".join(lines)


def render_baseline_diff_text(diff, lang: str = "en") -> str:
    """Render a baseline diff as readable text."""
    es = str(lang).lower().startswith("es")
    if not isinstance(diff, dict):
        return str(diff)
    lines: list[str] = []
    title = ("Pedacito Security Mode — diferencias de línea base"
             if es else "Pedacito Security Mode — baseline diff")
    lines.append(title)
    labels = {
        "new_hosts": ("New hosts", "Hosts nuevos"),
        "removed_hosts": ("Removed hosts", "Hosts retirados"),
        "newly_opened_ports": ("Newly opened ports", "Puertos abiertos nuevos"),
        "closed_ports": ("Closed ports", "Puertos cerrados"),
        "changed_certs": ("Changed certificates", "Certificados cambiados"),
        "new_findings": ("New findings", "Hallazgos nuevos"),
        "resolved_findings": ("Resolved findings",
                              "Hallazgos resueltos"),
        "unchanged": ("Unchanged findings", "Hallazgos sin cambios"),
    }
    for key, (en, sp) in labels.items():
        items = diff.get(key) or []
        lines.append(f"{(sp if es else en)} ({len(items)}):")
        if not items:
            lines.append("  none")
            continue
        for item in items:
            if not isinstance(item, dict):
                lines.append(f"  - {item}")
                continue
            if key in ("new_hosts", "removed_hosts"):
                lines.append(
                    f"  - {item.get('host', '')} "
                    f"ports={item.get('ports', [])}")
            elif key in ("newly_opened_ports", "closed_ports"):
                lines.append(
                    f"  - {item.get('host', '')}:{item.get('port', '')} "
                    f"({item.get('service', '')})")
            elif key == "changed_certs":
                fields = item.get("fields") or sorted(
                    (item.get("changes") or {}).keys())
                lines.append(
                    f"  - {item.get('host', '')}:{item.get('port', '')} "
                    f"changed={','.join(str(f) for f in fields)}")
            else:
                sev = security_mode.severity_label(
                    str(item.get("severity") or "info"))
                lines.append(
                    f"  - [{sev}] {item.get('title', '')} "
                    f"({item.get('id', '')})")
    return "\n".join(lines)


def render_lan_diff_text(diff, lang: str = "en") -> str:
    return render_baseline_diff_text(diff, lang=lang)


def render_diff_text_report(diff, lang: str = "en") -> str:
    return render_baseline_diff_text(diff, lang=lang)


def render_lan_diff_report(diff, lang: str = "en") -> str:
    return render_baseline_diff_text(diff, lang=lang)
