"""Defensive-only local cyber-defense checks and scope authorization.

This module is deliberately local and non-invasive:

* The scope gate accepts only loopback, RFC1918 private networks, IPv6 ULA,
  Tailscale ``100.64.0.0/10`` and ``*.ts.net`` targets. Public IPs, CIDRs and
  arbitrary hostnames are refused closed; DNS resolution is never attempted.
* Non-loopback targets require explicit confirmation (``confirm_scope=True`` /
  ``--confirm-scope``).
* Every check is unprivileged. Unavailable checks are reported honestly as
  ``skipped — requires elevation`` instead of escalating or invoking sudo.
* No network client library is imported and no outbound connection is made;
  ``network_calls`` in the report is always 0.
"""

from __future__ import annotations

import importlib.metadata
import ipaddress
import os
import platform
import re
import shutil
import stat
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

__all__ = [
    "ELEVATION_SKIPPED",
    "SEVERITIES",
    "SEVERITY_LABELS",
    "SecurityScopeError",
    "render_text_report",
    "run_local_security_scan",
    "run_scan",
    "run_security_scan",
    "severity_label",
    "validate_scope",
]

SEVERITIES = ("critical", "high", "medium", "low", "info")
SEVERITY_LABELS = {
    "critical": "Critical",
    "high": "High",
    "medium": "Medium",
    "low": "Low",
    "info": "Info",
}
ELEVATION_SKIPPED = "skipped — requires elevation"


def severity_label(severity: str) -> str:
    """Return the canonical display label for a severity value."""
    sev = str(severity or "info").strip().lower()
    if sev not in SEVERITY_LABELS:
        sev = "info"
    return SEVERITY_LABELS[sev]

_LOOPBACK_V4 = ipaddress.ip_network("127.0.0.0/8")
_LOOPBACK_V6 = ipaddress.ip_network("::1/128")
_PRIVATE_V4 = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
)
_TAILSCALE_V4 = (ipaddress.ip_network("100.64.0.0/10"),)
_ULA_V6 = (ipaddress.ip_network("fc00::/7"),)
_HOST_LABEL_RX = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")


class SecurityScopeError(ValueError):
    """A scan target is outside the allowed loopback/private/Tailscale scope."""


def _split_targets(targets) -> list[str]:
    if targets is None:
        return []
    if isinstance(targets, str):
        raw_items = [targets]
    else:
        try:
            raw_items = list(targets)
        except TypeError:
            raw_items = [targets]
    out: list[str] = []
    for item in raw_items:
        if isinstance(item, (list, tuple)):
            out.extend(_split_targets(item))
            continue
        if not isinstance(item, str):
            raise SecurityScopeError(f"invalid scan target: {item!r}")
        for token in item.split(","):
            token = token.strip()
            if token:
                out.append(token)
    return out


def _unwrap_ip(ip):
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None:
        return mapped
    return ip


def _classify_ip(ip) -> str:
    """Return 'loopback', 'private', 'tailscale' or '' (refused)."""
    ip = _unwrap_ip(ip)
    if isinstance(ip, ipaddress.IPv4Address):
        if ip in _LOOPBACK_V4:
            return "loopback"
        if any(ip in net for net in _PRIVATE_V4):
            return "private"
        if any(ip in net for net in _TAILSCALE_V4):
            return "tailscale"
        return ""
    if ip == ipaddress.IPv6Address("::1"):
        return "loopback"
    if any(ip in net for net in _ULA_V6):
        return "private"
    return ""


def _classify_network(net) -> str:
    """Return 'loopback', 'private', 'tailscale' or '' (refused)."""
    if net.version == 4:
        if net.subnet_of(_LOOPBACK_V4):
            return "loopback"
        if any(net.subnet_of(item) for item in _PRIVATE_V4):
            return "private"
        if any(net.subnet_of(item) for item in _TAILSCALE_V4):
            return "tailscale"
        return ""
    if net.version == 6:
        if net.subnet_of(_LOOPBACK_V6):
            return "loopback"
        if any(net.subnet_of(item) for item in _ULA_V6):
            return "private"
        return ""
    return ""


def _is_tailscale_hostname(value: str) -> bool:
    low = value.strip().lower().rstrip(".")
    if low == "*.ts.net":
        return True
    wildcard = low.startswith("*.")
    host = low[2:] if wildcard else low
    if not host.endswith(".ts.net"):
        return False
    labels = host.split(".")
    if len(labels) < 3 or labels[-2:] != ["ts", "net"]:
        return False
    for label in labels:
        if not label or not _HOST_LABEL_RX.match(label):
            return False
    return True


def validate_scope(targets, *, confirm_scope: bool = False) -> list[str]:
    """Validate and normalise scan targets against the defensive scope gate.

    Allowed: IPv4/IPv6 loopback, RFC1918 private IPv4, IPv6 ULA ``fc00::/7``,
    Tailscale ``100.64.0.0/10`` and ``*.ts.net`` hostnames. Public/non-private
    addresses, CIDRs and arbitrary public hostnames raise
    :class:`SecurityScopeError`. Every non-loopback target requires
    ``confirm_scope=True``; otherwise :class:`SecurityScopeError` is raised
    mentioning confirmation. No network name is ever resolved or contacted.
    """
    normalized = _split_targets(targets)
    if not normalized:
        return []
    needs_confirmation: list[str] = []
    for target in normalized:
        low = target.strip().lower().rstrip(".")
        if low == "localhost":
            continue
        if _is_tailscale_hostname(low):
            needs_confirmation.append(target)
            continue
        if "/" in target:
            try:
                net = ipaddress.ip_network(target, strict=False)
            except ValueError:
                raise SecurityScopeError(
                    f"refusing invalid/unsupported scan target {target!r}: "
                    "only loopback, RFC1918 private networks, IPv6 ULA "
                    "fc00::/7, Tailscale 100.64.0.0/10 and *.ts.net are "
                    "allowed"
                ) from None
            kind = _classify_network(net)
            if not kind:
                raise SecurityScopeError(
                    f"refusing non-private/public CIDR {target!r}: only "
                    "loopback, RFC1918 private networks, IPv6 ULA fc00::/7 "
                    "and Tailscale 100.64.0.0/10 are allowed"
                )
            if kind != "loopback":
                needs_confirmation.append(target)
            continue
        try:
            ip = ipaddress.ip_address(target)
        except ValueError:
            raise SecurityScopeError(
                f"refusing arbitrary/public hostname {target!r}: only "
                "localhost, *.ts.net, loopback and private IP/CIDR targets "
                "are allowed; network names are never resolved"
            ) from None
        kind = _classify_ip(ip)
        if not kind:
            raise SecurityScopeError(
                f"refusing non-private/public address {target!r}: only "
                "loopback, RFC1918 private networks, IPv6 ULA fc00::/7 and "
                "Tailscale 100.64.0.0/10 are allowed"
            )
        if kind != "loopback":
            needs_confirmation.append(target)
    if needs_confirmation and not confirm_scope:
        raise SecurityScopeError(
            "scope confirmation required for non-loopback target(s): "
            + ", ".join(needs_confirmation)
            + " — re-run with explicit confirmation (--confirm-scope / "
              "confirm_scope=True) to scan private or Tailscale scope"
        )
    return normalized


# ---------------------------------------------------------------------------
# Report construction helpers
# ---------------------------------------------------------------------------

def _finding(
    finding_id: str,
    severity: str,
    category: str,
    title: str,
    detail: str,
    remediation: str = "",
    status: str = "warning",
    risk_explanation: str | None = None,
    evidence: str | None = None,
    **extra: Any,
) -> dict[str, Any]:
    sev = str(severity or "info").strip().lower()
    if sev not in SEVERITIES:
        sev = "info"
    st = str(status or "warning").strip().lower()
    if st not in ("ok", "warning", "skipped", "error"):
        st = "warning"
    finding: dict[str, Any] = {
        "id": str(finding_id or category or "finding"),
        "severity": sev,
        "category": str(category or "general"),
        "title": str(title or ""),
        "detail": str(detail or ""),
        "remediation": str(remediation or ""),
        "status": st,
    }
    if risk_explanation is not None:
        finding["risk_explanation"] = str(risk_explanation)
    if evidence is not None:
        finding["evidence"] = evidence
    for key, value in extra.items():
        if key not in finding:
            finding[key] = value
    return finding


def _check(name: str, status: str, detail: str) -> dict[str, str]:
    st = str(status or "ok").strip().lower()
    if st not in ("ok", "warning", "skipped", "error"):
        st = "ok"
    return {"name": str(name), "status": st, "detail": str(detail or "")}


def _empty_report(*, mode: str, offline: bool, scope: list[str],
                  findings: list[dict] | None = None,
                  checks: list[dict] | None = None) -> dict[str, Any]:
    items = list(findings or [])
    summary = {
        "total": len(items),
        "high": sum(1 for f in items
                    if f.get("severity") in ("critical", "high")),
        "medium": sum(1 for f in items if f.get("severity") == "medium"),
        "low": sum(1 for f in items if f.get("severity") == "low"),
        "info": sum(1 for f in items if f.get("severity") == "info"),
        "skipped": sum(1 for f in items if f.get("status") == "skipped"),
    }
    return {
        "ok": True,
        "mode": mode,
        "offline": bool(offline),
        "scope": list(scope or []),
        "findings": items,
        "checks": list(checks or []),
        "network_calls": 0,
        "summary": summary,
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }


def _refused_report(reason: str, *, offline: bool,
                    targets: list[str]) -> dict[str, Any]:
    report = _empty_report(
        mode="network" if targets else "local",
        offline=offline,
        scope=list(targets or []),
    )
    report["ok"] = False
    report["refused"] = True
    report["error"] = str(reason)
    return report


# ---------------------------------------------------------------------------
# (a) Listening ports / bound interfaces / owning processes
# ---------------------------------------------------------------------------

_DB_PORTS = {
    5432: "PostgreSQL database",
    3306: "MySQL/MariaDB database",
    6379: "Redis database",
    27017: "MongoDB database",
    1433: "Microsoft SQL Server database",
    11211: "Memcached service",
}
_DEV_WEB_PORTS = {8000, 8080, 8081, 3000, 5173}
# Benign local discovery/control UDP services (mDNS, LLMNR, SSDP,
# WS-Discovery, NetBIOS, DHCP, NTP, Tailscale WireGuard, KDE Connect).
_BENIGN_UDP_PORTS = frozenset({
    5353, 5355, 1900, 3702, 137, 138, 139, 67, 68, 123, 41641, 1716,
})


def _decode_proc_ip(hex_addr: str, ipv6: bool) -> str:
    try:
        raw = bytes.fromhex(hex_addr)
        if ipv6:
            if len(raw) != 16:
                return hex_addr
            ordered = b"".join(raw[i:i + 4][::-1] for i in range(0, 16, 4))
            return str(ipaddress.IPv6Address(ordered))
        if len(raw) != 4:
            return hex_addr
        return str(ipaddress.IPv4Address(raw[::-1]))
    except (ValueError, OSError):
        return hex_addr


def _proc_socket_pids() -> dict[str, int]:
    mapping: dict[str, int] = {}
    proc_root = "/proc"
    try:
        entries = os.listdir(proc_root)
    except OSError:
        return mapping
    for name in entries:
        if not name.isdigit():
            continue
        fd_dir = os.path.join(proc_root, name, "fd")
        try:
            fds = os.listdir(fd_dir)
        except OSError:
            continue
        for fd in fds:
            try:
                target = os.readlink(os.path.join(fd_dir, fd))
            except OSError:
                continue
            if target.startswith("socket:[") and target.endswith("]"):
                inode = target[8:-1]
                if inode:
                    mapping.setdefault(inode, int(name))
    return mapping


def _proc_label(pid: int) -> str:
    comm = ""
    cmdline = ""
    try:
        comm = Path(f"/proc/{pid}/comm").read_text(
            encoding="utf-8", errors="replace").strip()
    except OSError:
        comm = ""
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
        cmdline = raw.replace(b"\x00", b" ").decode(
            "utf-8", errors="replace").strip()
    except OSError:
        cmdline = ""
    label = (f"{comm} ({cmdline})"
             if cmdline and comm and comm not in cmdline
             else (cmdline or comm or f"pid {pid}"))
    if len(label) > 180:
        label = label[:177].rstrip() + "..."
    return label


def _parse_proc_net(path: str, ipv6: bool, proto: str) -> list[dict]:
    out: list[dict] = []
    try:
        text = Path(path).read_text(encoding="ascii", errors="replace")
    except OSError:
        return out
    for line in text.splitlines()[1:]:
        parts = line.split()
        if len(parts) < 10:
            continue
        local = parts[1]
        remote = parts[2] if len(parts) > 2 else ""
        state = parts[3].upper()
        inode = parts[9]
        if ":" not in local:
            continue
        ip_hex, _, port_hex = local.partition(":")
        try:
            port = int(port_hex, 16)
        except ValueError:
            continue
        if port <= 0:
            continue
        # A connected socket (non-zero remote port) is a client/established
        # flow, not a listening bind. This mostly removes browser ephemeral
        # UDP sockets from /proc/net/udp*; TCP LISTEN already has remote 0.
        remote_port = 0
        if ":" in remote:
            try:
                remote_port = int(remote.rpartition(":")[2], 16)
            except ValueError:
                remote_port = 0
        if remote_port > 0:
            continue
        if proto == "tcp" and state != "0A":
            continue
        if proto == "udp" and state not in ("07", "01", "0A"):
            continue
        out.append({
            "address": _decode_proc_ip(ip_hex, ipv6),
            "port": port,
            "protocol": proto,
            "inode": inode,
        })
    return out


def _split_host_port(token: str) -> tuple[str, int | None]:
    token = str(token or "").strip()
    if not token:
        return "", None
    if token.startswith("["):
        host, _, rest = token[1:].partition("]")
        port = rest[1:] if rest.startswith(":") else ""
        try:
            return host, int(port) if port else None
        except ValueError:
            return host, None
    if ":" in token:
        host, _, port = token.rpartition(":")
        if port.isdigit():
            return host, int(port)
    return token, None


def _probe_proc_net() -> tuple[list[dict], bool]:
    files = (
        ("/proc/net/tcp", False, "tcp"),
        ("/proc/net/tcp6", True, "tcp"),
        ("/proc/net/udp", False, "udp"),
        ("/proc/net/udp6", True, "udp"),
    )
    available = any(Path(p).exists() for p, _, _ in files)
    entries: list[dict] = []
    for path, ipv6, proto in files:
        entries.extend(_parse_proc_net(path, ipv6, proto))
    if not entries:
        return [], available
    pid_by_inode = _proc_socket_pids() if entries else {}
    seen: set[tuple] = set()
    out: list[dict] = []
    for entry in entries:
        key = (entry.get("protocol"), entry.get("address"),
               entry.get("port"), entry.get("inode"))
        if key in seen:
            continue
        seen.add(key)
        pid = pid_by_inode.get(str(entry.get("inode") or ""))
        if pid is not None:
            entry["pid"] = pid
            entry["process"] = _proc_label(pid)
        out.append(entry)
    return out, available


def _run_probe_cmd(argv: list[str], timeout: float = 2.5):
    try:
        return subprocess.run(
            argv, capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def _probe_ss() -> list[dict]:
    binary = shutil.which("ss")
    if not binary:
        return []
    res = _run_probe_cmd([binary, "-lntu"])
    if res is None or res.returncode != 0 or not res.stdout:
        return []
    out: list[dict] = []
    for line in res.stdout.splitlines()[1:]:
        tokens = line.split()
        if len(tokens) < 5:
            continue
        proto_raw = tokens[0].lower()
        proto = "tcp" if proto_raw.startswith("tcp") else (
            "udp" if proto_raw.startswith("udp") else "")
        if not proto:
            continue
        state = tokens[1].upper()
        if proto == "tcp" and state != "LISTEN":
            continue
        local = tokens[4]
        host, port = _split_host_port(local)
        if not port:
            continue
        if host in ("*", ""):
            host = "0.0.0.0"
        process = ""
        m = re.search(r'users:\(\("([^"]+)",pid=(\d+)', line)
        if m:
            process = f"{m.group(1)} (pid {m.group(2)})"
        out.append({
            "address": host,
            "port": port,
            "protocol": proto,
            "process": process,
        })
    return out


def _probe_lsof() -> list[dict]:
    binary = shutil.which("lsof")
    if not binary:
        return []
    res = _run_probe_cmd([binary, "-nP", "-i"])
    if res is None or res.returncode != 0 or not res.stdout:
        return []
    out: list[dict] = []
    for line in res.stdout.splitlines()[1:]:
        tokens = line.split()
        if len(tokens) < 9:
            continue
        proto = tokens[7].lower()
        if proto not in ("tcp", "udp"):
            continue
        if proto == "tcp" and "LISTEN" not in line.upper():
            continue
        name = tokens[8]
        host, port = _split_host_port(name)
        if not port:
            continue
        if host in ("*", ""):
            host = "0.0.0.0"
        process = tokens[0]
        pid = tokens[1] if len(tokens) > 1 else ""
        out.append({
            "address": host,
            "port": port,
            "protocol": proto,
            "process": f"{process} (pid {pid})" if pid else process,
        })
    return out


def _probe_netstat() -> list[dict]:
    binary = shutil.which("netstat")
    if not binary:
        return []
    argv = [binary, "-lntu"] if os.name != "nt" else [binary, "-ano"]
    res = _run_probe_cmd(argv)
    if res is None or res.returncode != 0 or not res.stdout:
        return []
    out: list[dict] = []
    for line in res.stdout.splitlines():
        tokens = line.split()
        if len(tokens) < 4:
            continue
        proto = tokens[0].lower()
        if proto.startswith("tcp"):
            proto_name = "tcp"
        elif proto.startswith("udp"):
            proto_name = "udp"
        else:
            continue
        if proto_name == "tcp" and not any(
                tok.upper() in ("LISTEN", "LISTENING") for tok in tokens[1:]):
            continue
        local = tokens[3]
        host, port = _split_host_port(local)
        if not port:
            continue
        if host in ("*", ""):
            host = "0.0.0.0"
        out.append({
            "address": host,
            "port": port,
            "protocol": proto_name,
        })
    return out


def _normalize_listener(item) -> dict | None:
    if not isinstance(item, dict):
        return None
    address = (item.get("address") or item.get("host")
               or item.get("local_address") or item.get("bind")
               or item.get("ip") or "")
    address = str(address or "").strip()
    port_raw = (item.get("port") if item.get("port") is not None
                else item.get("local_port"))
    port: int | None = None
    if port_raw is not None and str(port_raw).strip():
        try:
            port = int(str(port_raw).strip())
        except ValueError:
            port = None
    if port is None and address:
        parsed_host, parsed_port = _split_host_port(address)
        if parsed_port is not None:
            address = parsed_host
            port = parsed_port
    if port is None or port <= 0:
        return None
    process = (item.get("process") or item.get("owner")
               or item.get("process_name") or item.get("command")
               or item.get("cmdline") or "")
    if not process and item.get("pid"):
        process = f"pid {item.get('pid')}"
    return {
        "address": address or "0.0.0.0",
        "port": int(port),
        "protocol": str(item.get("protocol") or item.get("proto") or "tcp"),
        "process": str(process or ""),
    }


def _probe_listeners() -> list[dict]:
    entries, proc_available = _probe_proc_net()
    if entries:
        return entries
    if proc_available:
        # /proc was readable and reported no bound sockets; still run a
        # best-effort fallback only when /proc parsing yielded nothing.
        for probe in (_probe_ss, _probe_lsof, _probe_netstat):
            try:
                found = probe()
            except Exception:
                found = []
            if found:
                return found
        return []
    for probe in (_probe_ss, _probe_lsof, _probe_netstat):
        try:
            found = probe()
        except Exception:
            found = []
        if found:
            return found
    return []


def _is_wildcard_address(address: str) -> bool:
    addr = str(address or "").strip().strip("[]").lower()
    addr = addr.split("%", 1)[0]
    return addr in ("", "0.0.0.0", "::", "::0", "*", "0:0:0:0:0:0:0:0",
                    "0000:0000:0000:0000:0000:0000:0000:0000")


def _is_loopback_address(address: str) -> bool:
    addr = str(address or "").strip().strip("[]").lower()
    addr = addr.split("%", 1)[0]
    if addr in ("localhost",):
        return True
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False
    ip = _unwrap_ip(ip)
    return _classify_ip(ip) == "loopback"


def _listener_service(address: str, port: int, process: str) -> tuple[str, bool]:
    """Return (human service label, sensitive_high_flag)."""
    proc_low = str(process or "").lower()
    if ("pedacito" in proc_low and "serve" in proc_low) or (
            "pdc" in proc_low and "serve" in proc_low):
        return "`pdc serve` (Pedacito local server)", True
    if "ollama" in proc_low or port == 11434:
        return "Ollama local LLM endpoint", True
    if "lemonade" in proc_low or port == 13305:
        return "Lemonade local LLM endpoint", True
    if ("lm studio" in proc_low or "lmstudio" in proc_low
            or "lm-studio" in proc_low or port == 1234):
        return "LM Studio local LLM endpoint", True
    if "llama" in proc_low:
        return "llama.cpp local inference endpoint", True
    for needle, label in (
            ("postgres", "PostgreSQL database"),
            ("mysqld", "MySQL/MariaDB database"),
            ("mariadbd", "MySQL/MariaDB database"),
            ("redis", "Redis database"),
            ("mongod", "MongoDB database"),
            ("memcached", "Memcached service"),
            ("sqlservr", "Microsoft SQL Server database")):
        if needle in proc_low:
            return label, True
    if port in _DB_PORTS:
        return _DB_PORTS[port], True
    if port in (8080, 8081, 8000):
        return "llama.cpp/local inference or dev web server", False
    if port in _DEV_WEB_PORTS:
        return "local dev/web server", False
    if proc_low:
        first = proc_low.split()[0]
        return f"local service ({first})", False
    return "local network service", False


def _check_listeners(listeners, findings: list[dict],
                     checks: list[dict]) -> None:
    try:
        if listeners is not None:
            raw_items = list(listeners)
        else:
            raw_items = _probe_listeners()
    except Exception as exc:
        checks.append(_check(
            "listening_ports", "error",
            f"listener probe failed cleanly: {type(exc).__name__}: {exc}"))
        return
    normalized: list[dict] = []
    seen_listeners: set[tuple] = set()
    for item in raw_items:
        norm = _normalize_listener(item)
        if norm is None:
            continue
        key = (str(norm.get("protocol") or "").lower(),
               str(norm.get("address") or "").lower(),
               int(norm.get("port") or 0),
               str(norm.get("process") or "")[:80])
        if key in seen_listeners:
            continue
        seen_listeners.add(key)
        normalized.append(norm)
    exposed = 0
    loopback_count = 0
    for item in normalized:
        address = str(item.get("address") or "")
        port = int(item.get("port") or 0)
        process = str(item.get("process") or "")
        protocol = str(item.get("protocol") or "tcp")
        if _is_loopback_address(address):
            loopback_count += 1
            continue
        proto_low = protocol.lower()
        # Benign UDP discovery/control services are not exposure findings.
        if proto_low == "udp" and port in _BENIGN_UDP_PORTS:
            continue
        # Multicast/broadcast sockets are discovery/mDNS bindings rather than
        # exposed host services; ignore them for exposure findings.
        addr_clean = address.strip().strip("[]").split("%", 1)[0]
        try:
            parsed_ip = ipaddress.ip_address(addr_clean)
        except ValueError:
            parsed_ip = None
        if parsed_ip is not None and (
                parsed_ip.is_multicast or parsed_ip.is_unspecified):
            if parsed_ip.is_unspecified:
                pass  # 0.0.0.0 / :: are wildcard binds
            else:
                continue
        wildcard = _is_wildcard_address(address)
        service, sensitive = _listener_service(address, port, process)
        # Ephemeral/high UDP ports are client-side sockets unless they map to
        # a known sensitive service; TCP behavior stays unchanged.
        if proto_low == "udp" and port > 1024 and not sensitive:
            continue
        bind_desc = f"{address or '0.0.0.0'}:{port}/{protocol}"
        proc_desc = process or "unknown process"
        if wildcard:
            exposed += 1
            severity = "high" if sensitive else "medium"
            findings.append(_finding(
                "exposed_listener", severity, "network",
                f"Exposed listener: {service} on {bind_desc}",
                f"The {service} is bound on a wildcard interface "
                f"({bind_desc}), reachable beyond loopback. Owning process: "
                f"{proc_desc}.",
                "Bind the service to 127.0.0.1/::1 when only local access is "
                "needed, or block the port with a host firewall and stop the "
                "service if it is not required.",
                status="warning",
            ))
        else:
            # A non-loopback specific interface bind is still reachable from
            # the local network, though less broad than a wildcard bind.
            exposed += 1
            severity = "medium" if sensitive else "low"
            findings.append(_finding(
                "network_listener", severity, "network",
                f"Network-bound listener: {service} on {bind_desc}",
                f"The {service} is bound to a non-loopback interface "
                f"({bind_desc}). Owning process: {proc_desc}.",
                "Confirm this LAN/Tailscale exposure is intentional; bind to "
                "loopback or firewall the port otherwise.",
                status="warning",
            ))
    if exposed:
        detail = (f"Found {exposed} non-loopback listener(s) across "
                  f"{len(normalized)} listening socket(s); "
                  f"{loopback_count} loopback-only binding(s).")
        checks.append(_check("listening_ports", "warning", detail))
    else:
        detail = (f"No exposed wildcard/non-loopback listeners detected "
                  f"({len(normalized)} listening socket(s); "
                  f"{loopback_count} loopback-only).")
        if not normalized:
            detail = ("No listening sockets detected via local unprivileged "
                      "probes; summary check ok.")
        checks.append(_check("listening_ports", "ok", detail))
        if normalized:
            findings.append(_finding(
                "loopback_only_listeners", "info", "network",
                "Listening services are loopback-only",
                detail,
                "No action needed; keep services bound to loopback unless "
                "remote access is intentional.",
                status="ok",
            ))


# ---------------------------------------------------------------------------
# (b) File / credential permission hygiene
# ---------------------------------------------------------------------------

_SSH_KEY_NAMES = ("id_rsa", "id_dsa", "id_ecdsa", "id_ed25519",
                  "id_sk_ed25519")


def _mode(path: Path) -> int | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return stat.S_IMODE(st.st_mode)


def _is_dir(path: Path) -> bool:
    try:
        return os.path.isdir(path)
    except OSError:
        return False


def _is_file(path: Path) -> bool:
    try:
        return os.path.isfile(path)
    except OSError:
        return False


def _fmt_mode(mode: int) -> str:
    return f"0o{mode:03o}"


def _check_permissions(home: Path | None, findings: list[dict],
                       checks: list[dict]) -> None:
    if os.name == "nt":
        checks.append(_check(
            "credential_permissions", "skipped",
            f"{ELEVATION_SKIPPED} — POSIX permission-bit checks are not "
            "available on Windows; review NTFS ACLs with administrator tools"))
        return
    try:
        base = Path(home).expanduser() if home is not None else Path.home()
    except Exception:
        base = Path.home()
    found = 0

    ssh_dir = base / ".ssh"
    if _is_dir(ssh_dir):
        mode = _mode(ssh_dir)
        if mode is not None and mode & 0o077:
            found += 1
            findings.append(_finding(
                "ssh_directory_permissions", "medium", "permissions",
                f"~/.ssh directory is group/world accessible "
                f"({_fmt_mode(mode)})",
                f"{ssh_dir} has mode {_fmt_mode(mode)}; it should be "
                "owner-only (0o700).",
                "Run `chmod 700 ~/.ssh` to restrict the directory to the "
                "owner.",
                status="warning",
            ))
        key_paths: list[Path] = []
        for name in _SSH_KEY_NAMES:
            candidate = ssh_dir / name
            if _is_file(candidate):
                key_paths.append(candidate)
        try:
            for child in sorted(ssh_dir.iterdir()):
                cname = child.name
                if (cname.startswith("id_") and not cname.endswith(".pub")
                        and _is_file(child) and child not in key_paths):
                    key_paths.append(child)
        except OSError:
            pass
        for key_path in key_paths:
            mode = _mode(key_path)
            if mode is not None and mode & 0o077:
                found += 1
                findings.append(_finding(
                    "ssh_private_key_permissions", "high", "permissions",
                    f"SSH private key is group/world readable: "
                    f"{key_path.name} ({_fmt_mode(mode)})",
                    f"{key_path} has mode {_fmt_mode(mode)}; private keys "
                    "must be owner-only and never group/world readable.",
                    f"Run `chmod 600 {key_path}` and rotate the key if it "
                    "may have been copied.",
                    status="warning",
                ))

    pedacito_dir = base / ".config" / "pedacito"
    if _is_dir(pedacito_dir):
        mode = _mode(pedacito_dir)
        if mode is not None and mode & 0o077:
            found += 1
            findings.append(_finding(
                "pedacito_config_permissions", "medium", "permissions",
                f"~/.config/pedacito directory is group/world accessible "
                f"({_fmt_mode(mode)})",
                f"{pedacito_dir} has mode {_fmt_mode(mode)}; the Pedacito "
                "config/state directory should be owner-only (0o700).",
                "Run `chmod 700 ~/.config/pedacito` to protect local "
                "configuration and credential metadata.",
                status="warning",
            ))

    candidate_paths: list[Path] = [
        base / ".env",
        base / ".netrc",
        base / ".npmrc",
        base / ".pypirc",
        base / ".aws" / "credentials",
        pedacito_dir / ".env",
    ]
    for directory in (pedacito_dir, base):
        for pattern in ("api_keys*", "credentials*"):
            try:
                candidate_paths.extend(sorted(directory.glob(pattern)))
            except OSError:
                pass
    # The .ssh key paths were already handled with high severity above; keep
    # them here only if a caller places them somewhere else via the patterns.
    seen: set[str] = set()
    for path in candidate_paths:
        try:
            key = str(path)
        except Exception:
            continue
        if key in seen or not _is_file(path):
            continue
        seen.add(key)
        mode = _mode(path)
        if mode is not None and mode & 0o077:
            found += 1
            rel = key
            try:
                rel = "~/" + path.relative_to(base).as_posix()
            except ValueError:
                pass
            findings.append(_finding(
                "credential_file_permissions", "high", "permissions",
                f"Credential/API-key file is group/world readable: "
                f"{rel} ({_fmt_mode(mode)})",
                f"{path} has mode {_fmt_mode(mode)}; API keys and "
                "credential files must not be group/world readable.",
                f"Run `chmod 600 {path}` and rotate the credential if it may "
                "have been exposed.",
                status="warning",
            ))
    if found:
        checks.append(_check(
            "credential_permissions", "warning",
            f"Found {found} file/directory permission issue(s) under {base} "
            "(metadata-only inspection; no secret contents read)."))
    else:
        checks.append(_check(
            "credential_permissions", "ok",
            f"No weak permissions found in checked credential locations "
            f"under {base}; missing directories/files are ignored."))


# ---------------------------------------------------------------------------
# (c) Firewall status
# ---------------------------------------------------------------------------

def _firewall_status_from_probe(result) -> tuple[str, str]:
    if isinstance(result, dict):
        status = str(result.get("status") or "unknown").strip().lower()
        detail = str(result.get("detail") or "").strip()
    else:
        status = str(result or "unknown").strip().lower()
        detail = ""
    if status not in ("active", "inactive", "unknown"):
        status = "unknown"
    return status, detail


def _needs_elevation_text(text: str) -> bool:
    low = str(text or "").lower()
    return any(needle in low for needle in (
        "permission denied", "must be root", "need to be root",
        "requires root", "requires elevation", "operation not permitted",
        "superuser", "access denied", "elevation", "run as root",
        "not authorized", "administrator",
    ))


def _probe_firewall_native() -> tuple[str, str]:
    system = platform.system().lower()
    if system == "linux":
        binary = shutil.which("ufw")
        if binary:
            res = _run_probe_cmd([binary, "status"])
            if res is not None:
                text = ((res.stdout or "") + "\n" + (res.stderr or "")).strip()
                low = text.lower()
                if "status: active" in low:
                    return "active", "ufw: " + text.splitlines()[0]
                if "status: inactive" in low:
                    return "inactive", "ufw: " + text.splitlines()[0]
                if _needs_elevation_text(text):
                    return "unknown", ELEVATION_SKIPPED
                if res.returncode != 0 and text:
                    return "unknown", f"ufw status unavailable: {text[:160]}"
        binary = shutil.which("firewall-cmd")
        if binary:
            res = _run_probe_cmd([binary, "--state"])
            if res is not None:
                text = ((res.stdout or "") + "\n" + (res.stderr or "")).strip()
                low = text.lower()
                if "running" in low and "not running" not in low:
                    return "active", "firewall-cmd: running"
                if "not running" in low:
                    return "inactive", "firewall-cmd: not running"
                if _needs_elevation_text(text):
                    return "unknown", ELEVATION_SKIPPED
        return ("unknown",
                "no unprivileged firewall tool available on Linux "
                f"({ELEVATION_SKIPPED})")
    if system == "darwin":
        binary = shutil.which("pfctl")
        if binary:
            res = _run_probe_cmd([binary, "-s", "info"])
            if res is not None:
                text = ((res.stdout or "") + "\n" + (res.stderr or "")).strip()
                low = text.lower()
                if "status: enabled" in low:
                    return "active", "pfctl: enabled"
                if "status: disabled" in low:
                    return "inactive", "pfctl: disabled"
                if _needs_elevation_text(text):
                    return "unknown", ELEVATION_SKIPPED
        return ("unknown",
                f"pfctl firewall probe unavailable ({ELEVATION_SKIPPED})")
    if system == "windows" or os.name == "nt":
        res = _run_probe_cmd(
            ["netsh", "advfirewall", "show", "allprofiles"])
        if res is not None:
            text = ((res.stdout or "") + "\n" + (res.stderr or "")).strip()
            low = text.lower()
            if "state" in low and re.search(r"state\s+on", low):
                if re.search(r"state\s+off", low):
                    return "inactive", "netsh: one or more profiles OFF"
                return "active", "netsh: firewall profiles ON"
            if _needs_elevation_text(text):
                return "unknown", ELEVATION_SKIPPED
        return ("unknown",
                f"Windows firewall status unavailable ({ELEVATION_SKIPPED})")
    return ("unknown",
            f"firewall status probe unavailable on {system or 'unknown OS'} "
            f"({ELEVATION_SKIPPED})")


def _check_firewall(firewall_probe, findings: list[dict],
                    checks: list[dict]) -> None:
    try:
        if firewall_probe is None:
            status, detail = _probe_firewall_native()
        elif callable(firewall_probe):
            status, detail = _firewall_status_from_probe(firewall_probe())
        else:
            status, detail = _firewall_status_from_probe(firewall_probe)
    except Exception as exc:
        detail = f"firewall probe failed: {type(exc).__name__}: {exc}"
        checks.append(_check("firewall_status", "error", detail))
        findings.append(_finding(
            "firewall_status_error", "info", "firewall",
            "Firewall probe failed",
            detail,
            "Check firewall status interactively with administrator/root "
            "privileges or supply a valid firewall probe.",
            status="error",
        ))
        return
    if status == "active":
        checks.append(_check(
            "firewall_status", "ok",
            detail or "Host firewall is active."))
    elif status == "inactive":
        checks.append(_check(
            "firewall_status", "warning",
            detail or "Host firewall is inactive."))
        findings.append(_finding(
            "firewall_inactive", "medium", "firewall",
            "Host firewall appears inactive",
            detail or "The local firewall probe reported inactive.",
            "Enable the host firewall (for example `ufw enable` or the OS "
            "firewall settings) and allow only the services you need.",
            status="warning",
        ))
    else:
        skipped_detail = detail or ELEVATION_SKIPPED
        if _needs_elevation_text(skipped_detail):
            if ELEVATION_SKIPPED not in skipped_detail:
                skipped_detail = f"{ELEVATION_SKIPPED} — {skipped_detail}"
            status_out = "skipped"
        else:
            status_out = "skipped"
            skipped_detail = f"firewall status unknown: {skipped_detail}"
        checks.append(_check("firewall_status", status_out, skipped_detail))
        findings.append(_finding(
            "firewall_status_skipped", "info", "firewall",
            "Firewall status could not be determined without elevation",
            skipped_detail,
            "Check firewall status interactively with administrator/root "
            "privileges; this scanner never escalates.",
            status="skipped",
        ))


# ---------------------------------------------------------------------------
# (d) SSH daemon / client hardening posture
# ---------------------------------------------------------------------------

def _parse_sshd_config(text: str) -> dict[str, str]:
    directives: dict[str, str] = {}
    in_match = False
    for raw_line in str(text or "").splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line:
            continue
        if line.lower().startswith("match "):
            in_match = True
            continue
        if in_match:
            # Directives inside a Match block are conditional; ignore them
            # for the global posture summary.
            continue
        if "=" in line and " " not in line.split("=", 1)[0].strip():
            key, _, value = line.partition("=")
        else:
            parts = line.split(None, 1)
            if not parts:
                continue
            key = parts[0]
            value = parts[1] if len(parts) > 1 else ""
        key = key.strip().lower()
        value = value.strip().split()[0] if value.strip() else ""
        if key and key not in directives:
            directives[key] = value.strip('"').strip("'")
    return directives


def _check_ssh(sshd_config, home: Path | None, findings: list[dict],
               checks: list[dict]) -> None:
    config_text: str | None = None
    source = ""
    if sshd_config is not None:
        config_text = str(sshd_config)
        source = "injected sshd_config"
    else:
        path = Path("/etc/ssh/sshd_config")
        try:
            config_text = path.read_text(encoding="utf-8", errors="replace")
            source = str(path)
        except PermissionError:
            checks.append(_check(
                "ssh_hardening", "skipped",
                f"{ELEVATION_SKIPPED} — {path} is not readable unprivileged"))
            findings.append(_finding(
                "sshd_config_unreadable", "info", "ssh",
                "SSH daemon configuration could not be read",
                f"{path} requires elevation to read; SSH daemon posture was "
                "not checked.",
                "Review /etc/ssh/sshd_config with administrator privileges.",
                status="skipped",
            ))
            config_text = None
        except OSError:
            checks.append(_check(
                "ssh_hardening", "skipped",
                f"skipped — {path} not found (sshd may not be installed or "
                "uses a different config path)"))
            findings.append(_finding(
                "sshd_config_not_found", "info", "ssh",
                "SSH daemon configuration not found",
                f"{path} was not present; SSH daemon hardening checks were "
                "skipped.",
                "If OpenSSH server is installed, verify its sshd_config "
                "location; otherwise no action is needed.",
                status="skipped",
            ))
            config_text = None

    ssh_issue_count = 0
    if config_text is not None:
        directives = _parse_sshd_config(config_text)
        permit_root = str(directives.get("permitrootlogin", "")).lower()
        password_auth = str(directives.get("passwordauthentication", "")).lower()
        pubkey_auth = str(directives.get("pubkeyauthentication", "")).lower()
        if permit_root == "yes":
            ssh_issue_count += 1
            findings.append(_finding(
                "sshd_permit_root_login", "high", "ssh",
                "sshd allows root login with PermitRootLogin yes",
                f"`PermitRootLogin yes` was found in {source}.",
                "Set `PermitRootLogin no` (or `prohibit-password`) in "
                "/etc/ssh/sshd_config and reload sshd.",
                status="warning",
            ))
        if password_auth == "yes":
            ssh_issue_count += 1
            findings.append(_finding(
                "sshd_password_authentication", "medium", "ssh",
                "sshd permits PasswordAuthentication yes",
                f"`PasswordAuthentication yes` was found in {source}; "
                "password logins are susceptible to guessing and reuse.",
                "Prefer key-based authentication: set "
                "`PasswordAuthentication no` and `PubkeyAuthentication yes` "
                "after verifying key access works.",
                status="warning",
            ))
        if pubkey_auth == "no":
            ssh_issue_count += 1
            findings.append(_finding(
                "sshd_pubkey_authentication", "medium", "ssh",
                "sshd disables PubkeyAuthentication",
                f"`PubkeyAuthentication no` was found in {source}; public-key "
                "authentication is recommended for SSH hardening.",
                "Set `PubkeyAuthentication yes` and use SSH keys instead of "
                "passwords.",
                status="warning",
            ))
        if password_auth == "" and permit_root == "yes":
            ssh_issue_count += 0
        if ssh_issue_count:
            checks.append(_check(
                "ssh_hardening", "warning",
                f"Found {ssh_issue_count} SSH daemon hardening issue(s) in "
                f"{source}."))
        else:
            checks.append(_check(
                "ssh_hardening", "ok",
                f"SSH daemon config ({source}) did not show known weak "
                "settings (PermitRootLogin yes / PasswordAuthentication yes "
                "/ PubkeyAuthentication no)."))

    # Client config weak permissions (~/.ssh/config) regardless of sshd state.
    try:
        base = Path(home).expanduser() if home is not None else Path.home()
    except Exception:
        base = Path.home()
    client_cfg = base / ".ssh" / "config"
    if os.name != "nt" and _is_file(client_cfg):
        mode = _mode(client_cfg)
        if mode is not None and mode & 0o077:
            findings.append(_finding(
                "ssh_client_config_permissions", "medium", "ssh",
                f"~/.ssh/config is group/world accessible ({_fmt_mode(mode)})",
                f"{client_cfg} has mode {_fmt_mode(mode)}; SSH client config "
                "should be owner-only (0o600).",
                "Run `chmod 600 ~/.ssh/config`.",
                status="warning",
            ))


# ---------------------------------------------------------------------------
# (e) Startup / cron / systemd persistence inspection
# ---------------------------------------------------------------------------

_SUSPICIOUS_PERSISTENCE_RX = re.compile(
    r"(?i)(?:\b(?:curl|wget|nc|netcat|ncat|socat)\b[^\n|]*\|\s*(?:ba)?sh\b"
    r"|/tmp/|/dev/shm/|base64\s+(?:-d|--decode)"
    r"|\bpython[0-9.]*\s+-c\b|\bperl\s+-e\b|powershell(?:\.exe)?\b"
    r"|certutil\b|chmod\s+\+x\b|\b(?:curl|wget)\b[^\n]*https?://)"
)


def _persistence_entry_suspicious(text: str) -> bool:
    for raw_line in str(text or "").splitlines():
        line = raw_line.strip()
        if not line or line.startswith(("#", ";", "//")):
            continue
        if _SUSPICIOUS_PERSISTENCE_RX.search(line):
            return True
    return False


def _read_small_text(path: Path, limit: int = 8192) -> str:
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            return fh.read(limit)
    except OSError:
        return ""


def _normalize_persistence_probe(result) -> dict[str, Any]:
    if result is None:
        return {"entries": [], "detail": "", "status": ""}
    if isinstance(result, dict):
        entries = (result.get("entries") or result.get("items")
                   or result.get("locations") or result.get("findings") or [])
        if isinstance(entries, (str, dict)):
            entries = [entries]
        return {
            "entries": list(entries),
            "detail": str(result.get("detail") or ""),
            "status": str(result.get("status") or ""),
        }
    if isinstance(result, (list, tuple, set)):
        return {"entries": list(result), "detail": "", "status": ""}
    return {"entries": [str(result)], "detail": "", "status": ""}


def _check_persistence(home: Path | None, persistence_probe,
                       findings: list[dict], checks: list[dict]) -> None:
    entries: list[dict] = []
    notes: list[str] = []
    skipped_locations: list[str] = []
    try:
        base = Path(home).expanduser() if home is not None else Path.home()
    except Exception:
        base = Path.home()

    if persistence_probe is not None:
        try:
            probe_result = (persistence_probe() if callable(persistence_probe)
                            else persistence_probe)
            normalized = _normalize_persistence_probe(probe_result)
        except Exception as exc:
            checks.append(_check(
                "persistence", "error",
                f"persistence probe failed: {type(exc).__name__}: {exc}"))
            return
        raw_entries = normalized["entries"]
        for raw in raw_entries:
            if isinstance(raw, dict):
                text = str(raw.get("detail") or raw.get("content")
                           or raw.get("command") or raw.get("path")
                           or raw)
                label = str(raw.get("path") or raw.get("name")
                            or raw.get("id") or "entry")
                suspicious = bool(raw.get("suspicious")) or (
                    _persistence_entry_suspicious(text)
                )
                entries.append({"path": label, "text": text,
                                "suspicious": suspicious})
            else:
                text = str(raw or "")
                entries.append({"path": text[:200], "text": text,
                                "suspicious": _persistence_entry_suspicious(
                                    text)})
        if normalized.get("detail"):
            notes.append(normalized["detail"])
    else:
        user_locations = [
            base / ".config" / "systemd" / "user",
            base / ".config" / "autostart",
            base / "Library" / "LaunchAgents",
        ]
        for loc in user_locations:
            if not _is_dir(loc):
                continue
            try:
                children = sorted(loc.iterdir())
            except PermissionError:
                skipped_locations.append(str(loc))
                continue
            except OSError:
                continue
            for child in children[:120]:
                if not child.is_file():
                    continue
                content = _read_small_text(child)
                suspicious = _persistence_entry_suspicious(content)
                entries.append({
                    "path": str(child),
                    "text": content[:1000],
                    "suspicious": suspicious,
                })

        system_cron_dirs = [Path("/etc/cron.d"), Path("/etc/systemd/system")]
        for loc in system_cron_dirs:
            if not loc.exists():
                continue
            try:
                children = sorted(loc.iterdir())
            except PermissionError:
                skipped_locations.append(str(loc))
                continue
            except OSError:
                continue
            for child in children[:200]:
                if not child.is_file():
                    continue
                # Only inspect likely unit/script files to keep the check
                # bounded; names are listed in the check detail.
                content = _read_small_text(child)
                suspicious = _persistence_entry_suspicious(content)
                if suspicious:
                    entries.append({
                        "path": str(child),
                        "text": content[:1000],
                        "suspicious": True,
                    })
                else:
                    notes.append(f"listed {child}")
        crontab_path = Path("/etc/crontab")
        if crontab_path.exists():
            try:
                content = crontab_path.read_text(
                    encoding="utf-8", errors="replace")
                if _persistence_entry_suspicious(content):
                    entries.append({
                        "path": str(crontab_path),
                        "text": content[:1000],
                        "suspicious": True,
                    })
                else:
                    notes.append("read /etc/crontab")
            except PermissionError:
                skipped_locations.append(str(crontab_path))
            except OSError:
                pass
        crontab_bin = shutil.which("crontab")
        if crontab_bin:
            res = _run_probe_cmd([crontab_bin, "-l"])
            if res is not None:
                text = ((res.stdout or "") + "\n" + (res.stderr or "")).strip()
                low = text.lower()
                if res.returncode == 0 and text:
                    if _persistence_entry_suspicious(text):
                        entries.append({
                            "path": "crontab -l",
                            "text": text[:1000],
                            "suspicious": True,
                        })
                    else:
                        notes.append("read user crontab")
                elif ("no crontab" not in low and text
                      and _needs_elevation_text(text)):
                    skipped_locations.append("crontab -l")

        for item in entries:
            notes.append(f"{'suspicious' if item.get('suspicious') else 'listed'}"
                         f" {item.get('path')}")

    suspicious_entries = [e for e in entries if e.get("suspicious")]
    for entry in suspicious_entries:
        findings.append(_finding(
            "suspicious_persistence", "medium", "persistence",
            f"Suspicious persistence entry: {entry.get('path')}",
            f"Entry {entry.get('path')} matched suspicious persistence "
            f"indicators: {str(entry.get('text') or '')[:300]}",
            "Review the startup/cron/systemd entry; remove it or replace it "
            "with a trusted service definition if unexpected.",
            status="warning",
        ))
    if skipped_locations:
        detail = (f"{ELEVATION_SKIPPED} — unreadable persistence location(s): "
                  + ", ".join(sorted(set(skipped_locations))))
        checks.append(_check("persistence", "skipped", detail))
        findings.append(_finding(
            "persistence_inspection_skipped", "info", "persistence",
            "Some persistence locations require elevation to inspect",
            detail,
            "Inspect the listed system locations with administrator/root "
            "privileges; this scanner never escalates.",
            status="skipped",
        ))
    elif suspicious_entries:
        checks.append(_check(
            "persistence", "warning",
            f"Found {len(suspicious_entries)} suspicious persistence "
            f"entry/entries; inspected {len(entries)} entry/entries."))
    else:
        checked = len(entries)
        detail = (f"Inspected {checked} user/system persistence entry/entries "
                  "without elevation; no suspicious indicators found.")
        if notes:
            detail += " Reviewed: " + "; ".join(notes[:8])
        checks.append(_check("persistence", "ok", detail))


# ---------------------------------------------------------------------------
# (f) Offline local Python / OS package advisory checks
# ---------------------------------------------------------------------------

def _os_release_string() -> str:
    try:
        text = platform.platform()
    except Exception:
        text = ""
    for path in (Path("/etc/os-release"), Path("/usr/lib/os-release")):
        try:
            if path.is_file():
                data = path.read_text(encoding="utf-8", errors="replace")
                for line in data.splitlines():
                    if line.startswith("PRETTY_NAME="):
                        val = line.split("=", 1)[1].strip().strip('"')
                        if val:
                            return val
        except OSError:
            continue
    return text or f"{platform.system()} {platform.release()}".strip()


def _check_advisories(offline: bool, advisory_probe, findings: list[dict],
                      checks: list[dict]) -> None:
    if advisory_probe is not None:
        try:
            result = (advisory_probe() if callable(advisory_probe)
                      else advisory_probe)
        except Exception as exc:
            checks.append(_check(
                "package_advisories", "error",
                f"advisory probe failed: {type(exc).__name__}: {exc}"))
            findings.append(_finding(
                "package_advisories_error", "info", "advisories",
                "Package advisory probe failed",
                f"advisory probe failed: {type(exc).__name__}: {exc}",
                "Supply a valid advisory probe or use the default offline "
                "local package summary.",
                status="error",
            ))
            return
        if isinstance(result, dict):
            status = str(result.get("status") or "ok").strip().lower()
            if status not in ("ok", "warning", "skipped", "error"):
                status = "ok"
            detail = str(result.get("detail") or "").strip()
            checks.append(_check("package_advisories", status,
                                 detail or "advisory probe completed"))
            raw_findings = (result.get("findings")
                            or result.get("advisories") or [])
            if isinstance(raw_findings, dict):
                raw_findings = [raw_findings]
            for item in raw_findings:
                if isinstance(item, dict):
                    findings.append(_finding(
                        str(item.get("id") or "package_advisory"),
                        str(item.get("severity") or "info"),
                        str(item.get("category") or "advisories"),
                        str(item.get("title") or "Package advisory"),
                        str(item.get("detail") or ""),
                        str(item.get("remediation") or ""),
                        status=str(item.get("status") or "warning"),
                    ))
                else:
                    findings.append(_finding(
                        "package_advisory", "info", "advisories",
                        "Package advisory", str(item), "", status="warning"))
            return
        items = result if isinstance(result, (list, tuple)) else [result]
        for item in items:
            if isinstance(item, dict):
                findings.append(_finding(
                    str(item.get("id") or "package_advisory"),
                    str(item.get("severity") or "info"),
                    str(item.get("category") or "advisories"),
                    str(item.get("title") or "Package advisory"),
                    str(item.get("detail") or ""),
                    str(item.get("remediation") or ""),
                    status=str(item.get("status") or "warning"),
                ))
            else:
                findings.append(_finding(
                    "package_advisory", "info", "advisories",
                    "Package advisory", str(item), "", status="warning"))
        checks.append(_check(
            "package_advisories", "ok",
            "advisory probe completed (probe owns any lookup behavior)"))
        return

    py_version = platform.python_version()
    try:
        dist_count = sum(1 for _ in importlib.metadata.distributions())
    except Exception:
        dist_count = 0
    os_name = _os_release_string()
    if offline:
        detail = (
            f"offline mode: inspected local Python {py_version}, "
            f"{dist_count} installed Python distribution(s), and OS "
            f"{os_name}; no external advisory database was queried "
            "(network_calls=0). No fabricated CVEs reported."
        )
        checks.append(_check("package_advisories", "ok", detail))
        findings.append(_finding(
            "package_advisories", "info", "advisories",
            "Offline local package advisory check",
            detail,
            "For current CVE data, review advisories from your OS package "
            "manager or a trusted advisory source separately; this command "
            "stays offline by default.",
            status="ok",
        ))
        try:
            major, minor = (int(x) for x in py_version.split(".")[:2])
            if (major, minor) < (3, 9):
                findings.append(_finding(
                    "eol_python_version", "low", "advisories",
                    f"Python {py_version} is end-of-life",
                    "The local Python interpreter is older than 3.9 and no "
                    "longer receives security updates.",
                    "Upgrade to a supported Python release.",
                    status="warning",
                ))
                checks[-1]["status"] = "warning"
        except Exception:
            pass
    else:
        detail = (
            f"online advisory lookup was not performed (offline-safe by "
            f"design): local Python {py_version}, {dist_count} installed "
            f"Python distribution(s), OS {os_name}; no external network "
            "calls were made (network_calls=0). Pass an explicit "
            "advisory_probe for custom advisory data."
        )
        checks.append(_check("package_advisories", "skipped", detail))
        findings.append(_finding(
            "package_advisories", "info", "advisories",
            "Online package advisory lookup skipped (offline-safe)",
            detail,
            "Run with --offline for the default honest local summary, or "
            "supply an advisory probe explicitly.",
            status="skipped",
        ))


# ---------------------------------------------------------------------------
# Public entry points
# ---------------------------------------------------------------------------

def run_local_security_scan(
    *,
    targets=None,
    confirm_scope: bool = False,
    offline: bool = True,
    home=None,
    root=None,
    cfg=None,
    listeners=None,
    firewall_probe=None,
    sshd_config=None,
    persistence_probe=None,
    advisory_probe=None,
) -> dict[str, Any]:
    """Run the defensive local security posture checks (zero network calls).

    ``targets`` (if supplied) are validated by :func:`validate_scope`; a scope
    refusal returns ``{"ok": False, "refused": True, "error": ...}`` instead
    of raising. With no targets the scan is local-only. ``home`` overrides the
    home directory used by permission/SSH/persistence checks, and the probe
    parameters let callers/tests inject controlled inputs.
    """
    offline_bool = bool(offline)
    raw_targets = _split_targets(targets)
    scope: list[str] = []
    if raw_targets:
        try:
            scope = validate_scope(
                raw_targets, confirm_scope=bool(confirm_scope))
        except SecurityScopeError as exc:
            return _refused_report(
                str(exc), offline=offline_bool, targets=raw_targets)
        mode = "local+network"
    else:
        mode = "local"

    findings: list[dict] = []
    checks: list[dict] = []
    _check_listeners(listeners, findings, checks)
    _check_permissions(home, findings, checks)
    _check_firewall(firewall_probe, findings, checks)
    _check_ssh(sshd_config, home, findings, checks)
    _check_persistence(home, persistence_probe, findings, checks)
    _check_advisories(offline_bool, advisory_probe, findings, checks)

    report = _empty_report(
        mode=mode, offline=offline_bool, scope=scope,
        findings=findings, checks=checks)
    # `root` and `cfg` are accepted for API compatibility/future local
    # project checks; this scanner never mutates project or config state.
    _ = root, cfg
    return report


run_security_scan = run_local_security_scan
run_scan = run_local_security_scan


def render_text_report(report: dict) -> str:
    """Render a scan report as readable human CLI/TUI output."""
    if not isinstance(report, dict):
        return str(report)
    lines: list[str] = []
    lines.append("Pedacito Security Mode — defensive local scan")
    if report.get("refused"):
        lines.append(f"REFUSED: {report.get('error') or 'scope not authorized'}")
    lines.append(
        f"Mode: {report.get('mode', 'local')} · "
        f"Offline: {bool(report.get('offline', True))} · "
        f"Network calls: {int(report.get('network_calls', 0) or 0)}")
    scope = report.get("scope") or []
    if scope:
        lines.append("Scope: " + ", ".join(str(s) for s in scope))
    if report.get("generated_at"):
        lines.append(f"Generated: {report.get('generated_at')}")

    summary = report.get("summary") or {}
    lines.append(
        "Summary: total={} high={} medium={} low={} info={} skipped={}".format(
            summary.get("total", 0), summary.get("high", 0),
            summary.get("medium", 0), summary.get("low", 0),
            summary.get("info", 0), summary.get("skipped", 0)))

    findings = report.get("findings") or []
    lines.append(f"Findings ({len(findings)}):")
    if not findings:
        lines.append("  none")
    for item in findings:
        if not isinstance(item, dict):
            lines.append(f"  - {item}")
            continue
        lines.append(
            "  [{}] {} [{}] ({})".format(
                str(item.get("severity", "info")).upper(),
                item.get("title", ""),
                item.get("status", ""),
                item.get("category", "")))
        if item.get("detail"):
            lines.append(f"    {item.get('detail')}")
        if item.get("remediation"):
            lines.append(f"    Remediation: {item.get('remediation')}")

    checks = report.get("checks") or []
    lines.append(f"Checks ({len(checks)}):")
    if not checks:
        lines.append("  none")
    for item in checks:
        if not isinstance(item, dict):
            lines.append(f"  - {item}")
            continue
        detail = str(item.get("detail") or "")
        status = str(item.get("status") or "")
        line = f"  - {item.get('name', '')}: {status}"
        if detail:
            line += f" — {detail}"
        lines.append(line)
    return "\n".join(lines)
