"""Secure remote workspace & mobile PWA server (WP-5204).

`pdc serve --host <addr> --allow-remote` exposes the same web GUI over the
network, guarded by device pairing, short-lived HMAC-signed bearer tokens,
CSRF and per-IP rate limiting, and read-only by default. The existing
background dev-server launcher (`pdc serve -- <command>`) is untouched; the CLI
dispatches to this module only when a remote flag is present (or no positional
command is given).

Hard security invariants (all enforced here):

1. A non-loopback bind is REFUSED unless `--allow-remote` is passed AND TLS is
   configured (`--tls-cert` + `--tls-key`, or `--tls-self-signed`), OR an
   explicit `--insecure-lan-http` is passed (which prints a loud warning).
2. `PairingManager`: a one-time 6-digit numeric pairing code (5-min TTL,
   verified with constant-time `hmac.compare_digest`) exchanges at `POST
   /api/remote/pair` for a short-lived HMAC-signed bearer token (default TTL
   1 h, capped at 24 h, revocable at `POST /api/remote/revoke`).
3. CSRF & rate limiting: mutating remote requests require
   `Authorization: Bearer <token>` AND a matching `X-Pedacito-CSRF` header;
   a per-IP token bucket rate-limits pairing (5 / 5 min) and API requests
   (120 / min), returning HTTP 429 on exhaustion.
4. Read-only review default (`remote_read_only = True`): remote/PWA sessions
   can inspect diffs, status and logs, and approve/deny permission prompts via
   `POST /api/remote/permission`, but cannot write files or run shell commands
   unless `--remote-write` is passed.

`remote_allow`, `remote_token_ttl_s` and `remote_read_only` are listed in
`config.EXEC_FIELDS`, so an untrusted `.pedacito.toml` can never enable a
remote bind.
"""

from __future__ import annotations

import hmac
import hashlib
import ipaddress
import json
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from collections import OrderedDict
from pathlib import Path
from urllib.parse import urlparse

__all__ = [
    "PAIRING_CODE_LENGTH",
    "PAIRING_CODE_TTL_S",
    "DEFAULT_TOKEN_TTL_S",
    "MAX_TOKEN_TTL_S",
    "PAIRING_COOKIE_NAME",
    "PRESET_VIEW_ONLY",
    "PRESET_PAUSE_APPROVE",
    "PRESET_FOLLOWUP_APPROVE",
    "GRANT_PRESETS",
    "GRANT_HARD_FORBIDDEN",
    "FORBIDDEN_MOBILE_DECISIONS",
    "ACTION_REVISION_HEADER",
    "ACTION_REQUEST_ID_HEADER",
    "ACTION_GRANT_ID_HEADER",
    "ACTION_NONCE_HEADER",
    "normalize_grant_preset",
    "grant_is_valid",
    "RateLimiter",
    "RemoteTokenStore",
    "PairingManager",
    "RemoteManager",
    "RemoteHandler",
    "RemoteServerError",
    "is_loopback_host",
    "is_loopback_address",
    "validate_bind",
    "reachable_bind_host",
    "detect_addresses",
    "detect_local_addresses",
    "discover_addresses",
    "detect_lan_addresses",
    "detect_tailscale_addresses",
    "select_primary_url",
    "tls_guidance",
    "tls_guidance_text",
    "build_tls_context",
    "install_routes",
    "run_remote",
]

PAIRING_CODE_LENGTH = 6
PAIRING_CODE_TTL_S = 300.0
DEFAULT_TOKEN_TTL_S = 3600
MAX_TOKEN_TTL_S = 86400

# The HttpOnly cookie a browser carries on EventSource (`/events`) and iframe
# (`/preview/...`) requests after pairing -- those clients cannot set the
# `Authorization` header, so the pairing session rides a cookie instead (W046).
PAIRING_COOKIE_NAME = "pedacito_pair"

PAIRING_RATE_CAPACITY = 5
PAIRING_RATE_WINDOW_S = 300.0
API_RATE_CAPACITY = 120
API_RATE_WINDOW_S = 60.0
# Static shell assets and Service-Worker precache fetches are public and
# bursty (one paired PWA load fetches ~55 modules/CSS plus the whole SHELL
# precache list). They get a separate, much wider bucket so they never drain
# the 120/min API budget (R9-NEW-01).
STATIC_RATE_CAPACITY = 1200
STATIC_RATE_WINDOW_S = 60.0

# Pairing codes are six numeric digits (leading zeros are meaningful).
_PAIRING_ALPHABET = "0123456789"

_ALLOWED_DECISIONS = ("allow", "allow_once", "allow_run", "allow_session",
                      "allow_always", "allow_project", "deny")

# -----------------------------------------------------------------------------
# WP-91001 Part B: preset-based scoped companion grants
# -----------------------------------------------------------------------------

PRESET_VIEW_ONLY = "view_only"
PRESET_PAUSE_APPROVE = "pause_approve"
PRESET_FOLLOWUP_APPROVE = "followup_approve"

# Capabilities granted by each host-side preset (default is View Only for
# every new pairing). Fine-grained subsets may be requested (Advanced), but
# never outside the preset's allowed set and never a hard-forbidden capability.
GRANT_PRESETS = {
    PRESET_VIEW_ONLY: {
        "label": "View Only",
        "capabilities": [],
    },
    PRESET_PAUSE_APPROVE: {
        "label": "Pause & Approve Diffs",
        "capabilities": [
            "pause", "stop", "approve_diff", "reject_diff",
            "approve_permission", "reject_permission",
        ],
    },
    PRESET_FOLLOWUP_APPROVE: {
        "label": "Follow-up + Approve",
        "capabilities": [
            "pause", "stop", "approve_diff", "reject_diff",
            "approve_permission", "reject_permission",
            "followup_prompt",
        ],
    },
}

DEFAULT_GRANT_TTL_S = 3600

# Zero-override hard-forbidden scope for every mobile companion grant
# (including aliases, so a malformed/alternate spelling can never slip past).
GRANT_HARD_FORBIDDEN = frozenset({
    "blanket_approve", "credentials", "policy_edit", "budget_raise",
    "unrestricted_shell", "shell", "write_file", "git_commit", "git_push",
    "settings_write",
    # aliases / alternate spellings
    "approve_all", "approve_always", "allow_all", "always_allow",
    "blanket_approval", "blanket_approvals", "blanket_approvals_grant",
    "credential", "credential_management", "manage_credentials",
    "credentials_management", "policy", "edit_policy", "policy_write",
    "budget", "raise_budget", "budget_edit", "shell_exec", "command_exec",
    "exec", "run_shell", "unrestricted_shell_exec", "write_files",
    "file_write", "write", "commit", "push", "git_write", "settings_write",
    "config_write", "write_settings", "update_settings", "settings_edit",
})

# Decisions that are unconditionally refused from a device-granted mobile
# companion. Only one-shot allow_once and deny are ever allowed.
FORBIDDEN_MOBILE_DECISIONS = frozenset({
    "allow_always", "allow_project", "allow_session", "allow_run", "allow",
})
_MOBILE_ALLOWED_DECISIONS = ("allow_once", "deny")

ACTION_REVISION_HEADER = "X-Pedacito-Revision"
ACTION_REQUEST_ID_HEADER = "X-Pedacito-Request-Id"
ACTION_GRANT_ID_HEADER = "X-Pedacito-Grant-Id"
ACTION_NONCE_HEADER = "X-Pedacito-Nonce"

_ACTION_BINDING_CAPACITY = 4096
_ACTION_BINDING_TTL_S = 3600.0

_PRESET_ALIASES = {
    "view_only": PRESET_VIEW_ONLY,
    "view-only": PRESET_VIEW_ONLY,
    "view only": PRESET_VIEW_ONLY,
    "viewonly": PRESET_VIEW_ONLY,
    "view": PRESET_VIEW_ONLY,
    "pause_approve": PRESET_PAUSE_APPROVE,
    "pause-approve": PRESET_PAUSE_APPROVE,
    "pauseapprove": PRESET_PAUSE_APPROVE,
    "pause_approve_diffs": PRESET_PAUSE_APPROVE,
    "pause-approve-diffs": PRESET_PAUSE_APPROVE,
    "pause approve": PRESET_PAUSE_APPROVE,
    "pause approve diffs": PRESET_PAUSE_APPROVE,
    "pause and approve": PRESET_PAUSE_APPROVE,
    "pause & approve": PRESET_PAUSE_APPROVE,
    "pause & approve diffs": PRESET_PAUSE_APPROVE,
    "pause and approve diffs": PRESET_PAUSE_APPROVE,
    "followup_approve": PRESET_FOLLOWUP_APPROVE,
    "followup-approve": PRESET_FOLLOWUP_APPROVE,
    "follow-up-approve": PRESET_FOLLOWUP_APPROVE,
    "follow_up_approve": PRESET_FOLLOWUP_APPROVE,
    "follow up approve": PRESET_FOLLOWUP_APPROVE,
    "follow-up approve": PRESET_FOLLOWUP_APPROVE,
    "follow up + approve": PRESET_FOLLOWUP_APPROVE,
    "follow-up + approve": PRESET_FOLLOWUP_APPROVE,
    "followup + approve": PRESET_FOLLOWUP_APPROVE,
    "followup approve": PRESET_FOLLOWUP_APPROVE,
}

_ALL_CAPABILITIES = tuple(
    cap for spec in GRANT_PRESETS.values()
    for cap in spec["capabilities"]
)

# Fine-grained aliases accepted on input and expanded to canonical caps.
_CAPABILITY_ALIASES = {
    "pause_stop": ("pause", "stop"),
    "pause_and_stop": ("pause", "stop"),
    "pause-stop": ("pause", "stop"),
    "approve_diffs": ("approve_diff", "reject_diff"),
    "approve-diffs": ("approve_diff", "reject_diff"),
    "diff_approval": ("approve_diff", "reject_diff"),
    "follow_up": ("followup_prompt",),
    "follow-up": ("followup_prompt",),
    "followup": ("followup_prompt",),
}


def normalize_grant_preset(value) -> str | None:
    """Resolve a preset id/label/hyphen alias to its canonical id, or None."""
    raw = str(value or "").strip().lower()
    if not raw:
        return None
    if raw in GRANT_PRESETS:
        return raw
    if raw in _PRESET_ALIASES:
        return _PRESET_ALIASES[raw]
    # Collapse separators / punctuation so "Pause & Approve Diffs" and
    # "pause-approve-diffs" normalize identically.
    key = raw.replace("&", " and ").replace("+", " and ")
    key = key.replace("_", " ").replace("-", " ").replace("/", " ")
    key = " ".join(key.split())
    if key in _PRESET_ALIASES:
        return _PRESET_ALIASES[key]
    return None


def _require_preset(value) -> str:
    preset = normalize_grant_preset(value)
    if preset is None:
        raise ValueError(f"unknown grant preset {value!r}")
    return preset


def _expand_capability(value) -> tuple[str, ...] | None:
    """Expand one requested capability/alias to canonical capability names.

    Returns None for an unknown capability. Hard-forbidden names expand to
    themselves so callers can explicitly refuse them.
    """
    raw = str(value or "").strip().lower()
    if not raw:
        return ()
    if raw in GRANT_HARD_FORBIDDEN:
        return (raw,)
    if raw in _CAPABILITY_ALIASES:
        return _CAPABILITY_ALIASES[raw]
    if raw in _ALL_CAPABILITIES:
        return (raw,)
    # Try separator-normalized spelling (e.g. "approve-diff").
    key = raw.replace("-", "_").replace(" ", "_")
    if key in GRANT_HARD_FORBIDDEN:
        return (key,)
    if key in _CAPABILITY_ALIASES:
        return _CAPABILITY_ALIASES[key]
    if key in _ALL_CAPABILITIES:
        return (key,)
    return None


def _resolve_capabilities(preset: str, capabilities) -> list[str]:
    """Validate requested capabilities against a preset (raises ValueError)."""
    allowed = list(GRANT_PRESETS[preset]["capabilities"])
    if capabilities is None:
        return allowed
    if isinstance(capabilities, str):
        raw_items = [capabilities]
    elif isinstance(capabilities, (list, tuple, set, frozenset)):
        raw_items = list(capabilities)
    else:
        raise ValueError(f"invalid grants capabilities {capabilities!r}")
    resolved: list[str] = []
    for raw in raw_items:
        name = str(raw or "").strip().lower()
        if not name:
            continue
        if name in GRANT_HARD_FORBIDDEN:
            raise ValueError(
                f"forbidden capability {name!r} is never allowed from a "
                "mobile companion grant")
        expanded = _expand_capability(name)
        if not expanded:
            if expanded is None:
                raise ValueError(f"unknown capability {name!r}")
            continue
        for cap in expanded:
            if cap in GRANT_HARD_FORBIDDEN:
                raise ValueError(
                    f"forbidden capability {cap!r} is never allowed from a "
                    "mobile companion grant")
            if cap not in allowed:
                raise ValueError(
                    f"capability {cap!r} is not allowed by preset {preset!r}")
            if cap not in resolved:
                resolved.append(cap)
    return resolved


def _new_grant_id() -> str:
    return "grant-" + secrets.token_urlsafe(12)


def grant_is_valid(device: dict | None, now: float | None = None) -> bool:
    """True when a device grant is unrevoked, unexpired, and its token valid."""
    if not isinstance(device, dict):
        return False
    now = time.time() if now is None else float(now)
    if device.get("revoked") or device.get("grant_revoked"):
        return False
    try:
        token_exp = int(device.get("expires_at") or 0)
        grant_exp = int(device.get("grant_expires_at") or 0)
    except (TypeError, ValueError):
        return False
    if token_exp <= now:
        return False
    if grant_exp <= now:
        return False
    return True


def _header_value(headers, name: str) -> str:
    if headers is None:
        return ""
    try:
        value = headers.get(name)
    except Exception:
        value = None
    if value not in (None, ""):
        return str(value).strip()
    low = name.lower()
    try:
        items = headers.items()
    except Exception:
        return ""
    for key, val in items:
        if str(key).lower() == low and val not in (None, ""):
            return str(val).strip()
    return ""


# W049: bounded idempotency receipts for remote permission decisions. A phone
# that loses connectivity after POSTing a decision may retry the same
# request_id/decision; the retry must confirm the applied decision without
# double-applying it, while a conflicting decision for the same request must be
# rejected with 409.
PERMISSION_RECEIPT_CAPACITY = 1024
PERMISSION_RECEIPT_TTL_S = 3600.0

# Clear re-pair instructions for a rejected one-time pairing code (W048). The
# code itself is never echoed back, so it cannot leak into logs or shell caches.
_PAIR_REJECT_DETAIL = {
    "expired": ("that pairing code has expired — request a fresh pairing code "
                "and try again"),
    "consumed": ("that pairing code was already used (codes are single-use) — "
                 "request a fresh pairing code and try again"),
    "invalid": "invalid pairing code — check the code and try again",
}


class RemoteServerError(RuntimeError):
    """A refused remote bind / TLS setup, reported to the CLI as exit 2."""


def is_loopback_host(host: str) -> bool:
    """True only when `host` is the literal ``localhost`` name or a loopback
    IP literal (``127.0.0.1``, ``::1``, ``127.0.0.0/8`` ...).

    The empty string (a wildcard ``0.0.0.0`` bind) and ``*.local`` (mDNS LAN)
    names are NOT loopback: treating them as such let a non-loopback bind skip
    the ``--allow-remote``/TLS gate in :func:`validate_bind`.
    """
    h = str(host or "").strip().strip("[]").strip().lower()
    if not h:
        return False
    if h == "localhost":
        return True
    h = h.partition("%")[0]
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def validate_bind(host: str, *, allow_remote: bool = False,
                  tls_cert: str | None = None, tls_key: str | None = None,
                  tls_self_signed: bool = False,
                  insecure_lan_http: bool = False) -> tuple[bool, str]:
    """Enforce the non-loopback bind invariant. Returns ``(allowed, reason)``."""
    if is_loopback_host(host):
        return True, ""
    if not allow_remote:
        return False, (
            "a non-loopback bind needs --allow-remote (the remote workspace "
            "is opt-in and disabled by default)")
    tls_ready = (bool(tls_cert) and bool(tls_key)) or tls_self_signed
    if not tls_ready and not insecure_lan_http:
        return False, (
            "a non-loopback bind needs TLS (--tls-cert + --tls-key, or "
            "--tls-self-signed); pass --insecure-lan-http only for a trusted "
            "VPN/SSH tunnel (insecure, prints a loud warning)")
    if not tls_ready and insecure_lan_http:
        return True, ("insecure LAN HTTP: traffic is unencrypted")
    return True, ""


_ADDR_LOOKUP_TIMEOUT_S = 0.75


def _getaddrinfo_bounded(host: str, port, family: int = socket.AF_UNSPEC,
                         timeout: float = _ADDR_LOOKUP_TIMEOUT_S) -> list:
    """Resolve `host` without letting a slow resolver stall address discovery.

    macOS mDNS / reverse-DNS lookups can block for tens of seconds (or longer
    in CI). Address advertising is best-effort, so run the lookup in a daemon
    thread and treat a timeout as no result instead of hanging the pairing
    endpoint or the server startup path.
    """
    result: list = []

    def _lookup() -> None:
        nonlocal result
        try:
            result = socket.getaddrinfo(host, port, family)
        except OSError:
            result = []

    worker = threading.Thread(target=_lookup, name="pedacito-addr-lookup",
                              daemon=True)
    worker.start()
    worker.join(timeout)
    if worker.is_alive():
        return []
    return result


def reachable_bind_host(bound_host: str) -> str:
    """The host to advertise for a wildcard bind (``0.0.0.0`` / ``::``).

    Advertising ``127.0.0.1`` for a ``--host 0.0.0.0`` bind is misleading: the
    loopback address is reachable from no other device. Resolve a non-loopback
    interface address instead (offline-safe: hostname + ``getaddrinfo``), and
    fall back to the literal wildcard when none is found. A concrete bind
    address is returned unchanged.
    """
    bound = str(bound_host or "").strip()
    if bound not in ("0.0.0.0", "::", ""):
        return bound
    try:
        hostname = socket.gethostname()
        for info in _getaddrinfo_bounded(hostname, None, socket.AF_INET):
            addr = info[4][0]
            try:
                if not ipaddress.ip_address(addr).is_loopback:
                    return addr
            except ValueError:
                continue
    except OSError:
        pass
    return bound or "0.0.0.0"


# -----------------------------------------------------------------------------
# local network address discovery (offline-safe, never shell=True)
# -----------------------------------------------------------------------------

_RFC1918_NETWORKS = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
)
_TAILSCALE_NETWORK = ipaddress.ip_network("100.64.0.0/10")
_TAILSCALE_IPV6_NETWORK = ipaddress.ip_network("fd7a:115c:a1e0::/48")

TLS_GUIDANCE_KEY = "gui.remote.tls_guidance"
_TLS_GUIDANCE_FALLBACK = {
    "en": ("Phone browsers warn about a self-signed certificate because they "
           "cannot verify who owns the connection, and that warning protects "
           "you. Do not continue past that warning. To remove it honestly, "
           "serve Pedacito with a certificate your phone trusts: a local CA "
           "certificate installed as a trusted profile on the phone (for "
           "example mkcert), or a Tailscale HTTPS certificate for your "
           "MagicDNS name (`tailscale cert <name>`)."),
    "es": ("Los navegadores de teléfono muestran una advertencia con un "
           "certificado autofirmado porque no pueden verificar quién controla "
           "la conexión, y esa advertencia te protege. No continúes tras esa "
           "advertencia. Para eliminarla de forma honesta, sirve Pedacito con "
           "un certificado en el que tu teléfono confíe: un certificado de "
           "una CA local instalado como perfil de confianza en el teléfono "
           "(por ejemplo mkcert), o un certificado HTTPS de Tailscale para tu "
           "nombre MagicDNS (`tailscale cert <name>`)."),
}


def tls_guidance_text(lang: str | None = None, *,
                      enabled: bool = False) -> str:
    """Plain-language, honest TLS certificate guidance (EN/ES).

    Never advises clicking through or bypassing a browser certificate warning.
    """
    from . import i18n

    code = i18n.normalize_lang(lang or "en")
    text = i18n.t(TLS_GUIDANCE_KEY, lang=code)
    if not text or text == TLS_GUIDANCE_KEY:
        text = _TLS_GUIDANCE_FALLBACK.get(code, _TLS_GUIDANCE_FALLBACK["en"])
    return text


def tls_guidance(lang: str | None = None, *, enabled: bool = False) -> dict:
    """Structured TLS guidance for the pair-code payload and CLI output."""
    code = "en"
    try:
        from . import i18n
        code = i18n.normalize_lang(lang or "en")
    except Exception:
        code = "en"
    return {
        "enabled": bool(enabled),
        "guidance_key": TLS_GUIDANCE_KEY,
        "guidance": tls_guidance_text(code, enabled=enabled),
        "lang": code,
    }


def is_loopback_address(ip: str | None) -> bool:
    """True for a loopback client IP (127.0.0.0/8, ::1, or IPv4-mapped ::1)."""
    raw = str(ip or "").strip()
    if raw.lower() == "localhost":
        return True
    try:
        addr = ipaddress.ip_address(raw.partition("%")[0])
    except ValueError:
        return False
    mapped = getattr(addr, "ipv4_mapped", None)
    if mapped is not None:
        addr = mapped
    return bool(addr.is_loopback)


def _url_host(address: str) -> str:
    value = str(address or "").strip()
    if ":" in value and not (value.startswith("[") and value.endswith("]")):
        return f"[{value}]"
    return value


def _is_rfc1918(address: str) -> bool:
    try:
        addr = ipaddress.ip_address(str(address or "").strip())
    except ValueError:
        return False
    return any(addr in net for net in _RFC1918_NETWORKS)


def _is_tailscale_ip(address: str) -> bool:
    try:
        addr = ipaddress.ip_address(str(address or "").strip())
    except ValueError:
        return False
    if addr.version == 4:
        return addr in _TAILSCALE_NETWORK
    return addr in _TAILSCALE_IPV6_NETWORK


def _tailscale_status() -> dict:
    """Best-effort `tailscale status --json` (argv-only, offline-safe)."""
    exe = shutil.which("tailscale")
    if not exe:
        return {}
    try:
        proc = subprocess.run(
            [exe, "status", "--json"], capture_output=True, timeout=2.0,
            shell=False, check=False)
    except (OSError, subprocess.SubprocessError):
        return {}
    if proc.returncode != 0:
        return {}
    try:
        data = json.loads((proc.stdout or b"").decode("utf-8", errors="replace"))
    except (ValueError, UnicodeDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _make_address_entry(kind: str, address: str, hostname: str, *,
                        port: int, scheme: str) -> dict:
    # Tailscale uses the MagicDNS hostname (needed for trusted HTTPS certs);
    # LAN/loopback URLs use the concrete address so no name lookup is required.
    url_host = hostname if (kind == "tailscale" and hostname) else address
    return {
        "kind": kind,
        "address": str(address),
        "hostname": str(hostname or ""),
        "url": f"{scheme}://{_url_host(url_host)}:{int(port)}/",
    }


def detect_lan_addresses(port: int = 8756, *, scheme: str = "http",
                         bind_host: str | None = None) -> list[dict]:
    """Detect reachable local Wi-Fi/LAN RFC1918 IPv4 addresses."""
    candidates: list[str] = []
    bound = str(bind_host or "").strip()
    if bound and bound not in ("0.0.0.0", "::", "") \
            and not is_loopback_host(bound):
        host = bound.strip("[]").partition("%")[0]
        if _is_rfc1918(host):
            candidates.append(host)

    # Hostname resolution catches the main interface without spawning tools.
    try:
        hostname = socket.gethostname()
        for info in _getaddrinfo_bounded(hostname, None, socket.AF_INET):
            addr = info[4][0]
            if _is_rfc1918(addr):
                candidates.append(addr)
    except OSError:
        pass

    # A UDP connect() selects the outbound interface without sending a packet.
    for target in (("10.255.255.255", 1), ("192.168.255.255", 1),
                   ("172.31.255.255", 1), ("8.8.8.8", 53)):
        sock = None
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.connect(target)
            addr = sock.getsockname()[0]
            if _is_rfc1918(addr):
                candidates.append(addr)
        except OSError:
            pass
        finally:
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass

    seen: set[str] = set()
    unique: list[str] = []
    for addr in candidates:
        if addr not in seen:
            seen.add(addr)
            unique.append(addr)
    try:
        unique.sort(key=lambda a: tuple(int(p) for p in a.split(".")))
    except ValueError:
        unique.sort()
    return [_make_address_entry("lan", addr, "", port=port, scheme=scheme)
            for addr in unique]


def detect_tailscale_addresses(port: int = 8756, *,
                               scheme: str = "http") -> list[dict]:
    """Detect the local node's private Tailscale IP and MagicDNS name."""
    status = _tailscale_status()
    self_info = status.get("Self") if isinstance(status.get("Self"), dict) \
        else {}
    ips = [str(x) for x in (self_info.get("TailscaleIPs") or [])
           if _is_tailscale_ip(str(x))]
    dns_name = str(self_info.get("DNSName") or "").strip().rstrip(".")
    if not ips or not dns_name:
        # Offline/hostname fallback: interface resolution or a *.ts.net name.
        try:
            hostname = socket.gethostname()
            if not dns_name and hostname.lower().endswith(".ts.net"):
                dns_name = hostname
            # Prefer IPv4 and bound the lookup: an unbounded AF_UNSPEC
            # getaddrinfo on macOS can block on IPv6/mDNS for minutes.
            for info in _getaddrinfo_bounded(hostname, None,
                                             socket.AF_INET):
                addr = info[4][0]
                if _is_tailscale_ip(addr):
                    ips.append(addr)
        except OSError:
            pass
    chosen = ""
    for addr in ips:
        try:
            if ipaddress.ip_address(addr).version == 4:
                chosen = addr
                break
        except ValueError:
            continue
    if not chosen and ips:
        chosen = ips[0]
    address = chosen or dns_name
    if not address:
        return []
    return [_make_address_entry("tailscale", address, dns_name,
                                port=port, scheme=scheme)]


def detect_addresses(port: int = 8756, *, scheme: str = "http",
                     bind_host: str | None = None,
                     include_loopback: bool = True) -> list[dict]:
    """Detect reachable addresses with kinds lan/tailscale/loopback.

    Wildcard/unset binds list every reachable LAN and Tailscale address plus
    loopback. A concrete non-loopback bind only advertises that address (and
    loopback); a loopback bind only advertises loopback, because advertising a
    LAN URL for a loopback-only listener would be misleading.
    """
    bound = str(bind_host or "").strip()
    port = int(port or 8756)
    scheme = str(scheme or "http")
    loopback = _make_address_entry("loopback", "127.0.0.1", "localhost",
                                   port=port, scheme=scheme)
    if is_loopback_host(bound):
        return [loopback] if include_loopback else []
    if bound and bound not in ("0.0.0.0", "::"):
        host = bound.strip("[]").partition("%")[0]
        kind = "tailscale" if _is_tailscale_ip(host) else "lan"
        entries = [_make_address_entry(kind, bound, "", port=port,
                                       scheme=scheme)]
        if include_loopback:
            entries.append(loopback)
        return entries
    entries = detect_lan_addresses(port, scheme=scheme, bind_host=bound)
    entries.extend(detect_tailscale_addresses(port, scheme=scheme))
    if include_loopback:
        entries.append(loopback)
    return entries


# Friendly aliases for callers/tests.
detect_local_addresses = detect_addresses
discover_addresses = detect_addresses


def select_primary_url(addresses: list[dict], *,
                       bind_host: str | None = None) -> str:
    """Pick the first usable URL (LAN, then Tailscale, then loopback)."""
    entries = [a for a in (addresses or []) if isinstance(a, dict) and a.get("url")]
    if not entries:
        return ""
    bound = str(bind_host or "").strip()
    if bound and bound not in ("0.0.0.0", "::", "") \
            and not is_loopback_host(bound):
        for entry in entries:
            if str(entry.get("address") or "").strip() == bound \
                    or str(entry.get("hostname") or "").strip() == bound:
                return str(entry["url"])
    for preferred in ("lan", "tailscale", "loopback"):
        for entry in entries:
            if entry.get("kind") == preferred:
                return str(entry["url"])
    return str(entries[0]["url"])


# -----------------------------------------------------------------------------
# token bucket
# -----------------------------------------------------------------------------

class RateLimiter:
    """A per-key token bucket. ``allow(key)`` consumes one token and reports
    whether the request may proceed; ``remaining(key)`` reports the balance."""

    def __init__(self, capacity: int, refill_per_second: float) -> None:
        self.capacity = float(capacity)
        self.rate = float(refill_per_second)
        self._buckets: dict[str, tuple[float, float]] = {}
        self._lock = threading.Lock()

    def _refill(self, key: str, now: float) -> float:
        bucket = self._buckets.get(key)
        if bucket is None:
            return self.capacity
        last, tokens = bucket
        return min(self.capacity, tokens + (now - last) * self.rate)

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        with self._lock:
            tokens = self._refill(key, now)
            if tokens >= 1.0:
                self._buckets[key] = (now, tokens - 1.0)
                self._prune_locked(now)
                return True
            self._buckets[key] = (now, tokens)
            self._prune_locked(now)
            return False

    def remaining(self, key: str) -> int:
        now = time.monotonic()
        with self._lock:
            return int(self._refill(key, now))

    def _prune_locked(self, now: float) -> None:
        if len(self._buckets) <= 4096:
            return
        stale = [k for k, (last, _t) in self._buckets.items()
                 if now - last > 3600.0]
        for k in stale:
            self._buckets.pop(k, None)
        if len(self._buckets) > 4096:
            overflow = len(self._buckets) - 4096
            oldest = sorted(self._buckets.items(), key=lambda item: item[1][0])
            for k, _ in oldest[:overflow]:
                self._buckets.pop(k, None)


# -----------------------------------------------------------------------------
# HMAC-signed bearer tokens
# -----------------------------------------------------------------------------

class RemoteTokenStore:
    """Short-lived, HMAC-SHA256-signed, revocable bearer tokens.

    A token is ``<token_id>.<expiry>.<sig>`` where ``sig`` covers
    ``token_id.expiry`` under a per-server secret. The matching CSRF value is a
    second HMAC over ``csrf:<token_id>``, returned alongside the token at
    pairing time and sent back in ``X-Pedacito-CSRF`` on mutating requests.

    The store also keeps bounded device metadata (device id = token id, label,
    timestamps, expiry, revocation) for one-click device listing and
    revocation. Revoking a device kills its token immediately.
    """

    DEVICE_REGISTRY_MAX = 256

    def __init__(self, *, secret: bytes | None = None,
                 default_ttl_s: int = DEFAULT_TOKEN_TTL_S,
                 max_ttl_s: int = MAX_TOKEN_TTL_S,
                 default_grant_ttl_s: int = DEFAULT_GRANT_TTL_S) -> None:
        self._secret = secret if secret is not None else secrets.token_bytes(32)
        self._default_ttl = int(default_ttl_s)
        self._max_ttl = int(max_ttl_s)
        self._default_grant_ttl = int(default_grant_ttl_s)
        self._revoked: dict[str, float] = {}
        self._devices: "OrderedDict[str, dict]" = OrderedDict()
        self.read_only_default = True
        self._lock = threading.Lock()

    def _sign(self, token_id: str, expiry_s: str) -> str:
        return hmac.new(self._secret,
                        f"{token_id}.{expiry_s}".encode("utf-8"),
                        hashlib.sha256).hexdigest()

    def _csrf_for(self, token_id: str) -> str:
        return hmac.new(self._secret,
                        f"csrf:{token_id}".encode("utf-8"),
                        hashlib.sha256).hexdigest()

    def issue(self, ttl_s: int | None = None, *,
              device_name: str | None = None,
              name: str | None = None,
              read_only: bool | None = None,
              preset: str | None = None,
              capabilities=None,
              project_id: str = "",
              session_id: str = "",
              grant_ttl_s: int | None = None,
              grant_expires_at: int | None = None,
              scope: dict | None = None,
              advanced: dict | None = None) -> dict:
        ttl = int(ttl_s or self._default_ttl)
        ttl = max(1, min(ttl, self._max_ttl))
        token_id = secrets.token_urlsafe(32)
        now = time.time()
        now_int = int(now)
        expiry = now_int + ttl
        expiry_s = str(expiry)
        token = f"{token_id}.{expiry_s}.{self._sign(token_id, expiry_s)}"
        label = str(device_name or name or "Paired device").strip()[:80] \
            or "Paired device"

        # Preset resolution: every new pairing defaults to View Only. The
        # legacy read_only=False argument is still accepted for compatibility
        # (an explicit legacy write pairing gets a non-view-only preset so
        # read_only stays consistent with the preset).
        if preset is None:
            if read_only is False:
                chosen_preset = PRESET_PAUSE_APPROVE
            else:
                chosen_preset = PRESET_VIEW_ONLY
        else:
            chosen_preset = _require_preset(preset)

        if isinstance(scope, dict):
            project_id = project_id or str(scope.get("project")
                                          or scope.get("project_id") or "")
            session_id = session_id or str(scope.get("session")
                                          or scope.get("session_id") or "")
        project_id = str(project_id or "")
        session_id = str(session_id or "")

        if capabilities is None:
            resolved_caps = list(GRANT_PRESETS[chosen_preset]["capabilities"])
            if isinstance(advanced, dict):
                # Compatibility: apply fine-grained toggles on top of preset.
                for key, value in advanced.items():
                    expanded = _expand_capability(key)
                    if not expanded or any(c in GRANT_HARD_FORBIDDEN
                                           or c not in resolved_caps
                                           for c in expanded):
                        continue
                    if value:
                        for cap in expanded:
                            if cap not in resolved_caps:
                                resolved_caps.append(cap)
                    elif value is False:
                        resolved_caps = [c for c in resolved_caps
                                         if c not in expanded]
        else:
            resolved_caps = _resolve_capabilities(chosen_preset, capabilities)

        if grant_expires_at is not None:
            grant_exp = min(int(grant_expires_at), expiry)
        else:
            gttl = (self._default_grant_ttl if grant_ttl_s is None
                    else max(0, int(grant_ttl_s)))
            grant_exp = min(expiry, now_int + gttl)

        grant_id = _new_grant_id()
        preset_label = GRANT_PRESETS[chosen_preset]["label"]
        device_read_only = (chosen_preset == PRESET_VIEW_ONLY)
        explicit_grant = bool(preset is not None or capabilities is not None
                              or advanced is not None)
        legacy_write = ((not self.read_only_default)
                        if read_only is None else (not bool(read_only)))
        if explicit_grant:
            legacy_write = False
        record = {
            "id": token_id,
            "name": label,
            "created_at": now_int,
            "last_seen": now_int,
            "expires_at": expiry,
            "revoked": False,
            "read_only": device_read_only,
            "preset": chosen_preset,
            "preset_label": preset_label,
            "grant_id": grant_id,
            "grant_issued_at": now_int,
            "grant_expires_at": grant_exp,
            "capabilities": resolved_caps,
            "project_id": project_id,
            "session_id": session_id,
            "legacy_write": bool(legacy_write),
            "explicit_grant": bool(explicit_grant),
        }
        with self._lock:
            self._prune_devices_locked(now)
            self._devices[token_id] = record
        grant_snapshot = self._grant_snapshot(dict(record))
        return {
            "token": token,
            "csrf": self._csrf_for(token_id),
            "token_id": token_id,
            "device_id": token_id,
            "expires_at": expiry,
            "ttl_s": ttl,
            "read_only": device_read_only,
            "preset": chosen_preset,
            "preset_label": preset_label,
            "grant_id": grant_id,
            "capabilities": list(resolved_caps),
            "grant_expires_at": grant_exp,
            "project_id": project_id,
            "session_id": session_id,
            "grant": grant_snapshot,
        }

    @staticmethod
    def _grant_snapshot(dev: dict) -> dict:
        preset = str(dev.get("preset") or PRESET_VIEW_ONLY)
        label = str(dev.get("preset_label")
                    or GRANT_PRESETS.get(preset, {}).get("label", preset))
        return {
            "device_id": str(dev.get("id") or ""),
            "grant_id": str(dev.get("grant_id") or ""),
            "preset": preset,
            "preset_label": label,
            "capabilities": list(dev.get("capabilities") or []),
            "read_only": bool(dev.get("read_only", preset == PRESET_VIEW_ONLY)),
            "project_id": str(dev.get("project_id") or ""),
            "session_id": str(dev.get("session_id") or ""),
            "issued_at": int(dev.get("grant_issued_at")
                             or dev.get("created_at") or 0),
            "expires_at": int(dev.get("grant_expires_at") or 0),
            "grant_expires_at": int(dev.get("grant_expires_at") or 0),
            "revoked": bool(dev.get("revoked") or dev.get("grant_revoked")),
        }

    def set_grant(self, device_id: str, preset: str, *,
                  capabilities=None,
                  project_id: str = "",
                  session_id: str = "",
                  ttl_s: float | None = None,
                  expires_at: int | None = None,
                  **_compat) -> dict | None:
        """Set/replace a device's scoped grant. Returns the updated device copy.

        Validates the preset and requested capabilities: unknown presets or
        capabilities, out-of-preset capabilities, and hard-forbidden
        capabilities raise ValueError. Unknown/revoked devices return None.
        """
        if "project" in _compat and not project_id:
            project_id = _compat.get("project") or ""
        if "session" in _compat and not session_id:
            session_id = _compat.get("session") or ""
        chosen_preset = _require_preset(preset)
        resolved_caps = _resolve_capabilities(chosen_preset, capabilities)
        did = str(device_id or "").strip()
        if not did:
            return None
        now = time.time()
        now_int = int(now)
        with self._lock:
            dev = self._devices.get(did)
            if dev is None or dev.get("revoked") or dev.get("grant_revoked"):
                return None
            token_expiry = int(dev.get("expires_at") or 0)
            if token_expiry <= now:
                return None
            if expires_at is not None:
                grant_exp = min(int(expires_at), token_expiry)
            elif ttl_s is not None:
                try:
                    ttl_val = max(0.0, float(ttl_s))
                except (TypeError, ValueError) as exc:
                    raise ValueError(f"invalid grant ttl {ttl_s!r}") from exc
                grant_exp = min(token_expiry, now_int + int(ttl_val))
            else:
                grant_exp = min(token_expiry,
                                now_int + self._default_grant_ttl)
            dev["preset"] = chosen_preset
            dev["preset_label"] = GRANT_PRESETS[chosen_preset]["label"]
            dev["grant_id"] = _new_grant_id()
            dev["grant_issued_at"] = now_int
            dev["grant_expires_at"] = grant_exp
            dev["capabilities"] = resolved_caps
            dev["project_id"] = str(project_id or "")
            dev["session_id"] = str(session_id or "")
            dev["read_only"] = (chosen_preset == PRESET_VIEW_ONLY)
            dev["legacy_write"] = False
            dev["explicit_grant"] = True
            dev["grant_revoked"] = False
            return dict(dev) | {"capabilities": list(resolved_caps)}

    def get_device(self, device_id: str) -> dict | None:
        did = str(device_id or "").strip()
        if not did:
            return None
        with self._lock:
            dev = self._devices.get(did)
            if dev is None:
                return None
            out = dict(dev)
            out["capabilities"] = list(dev.get("capabilities") or [])
            return out

    def device_for_token(self, token: str) -> dict | None:
        """Validate a bearer token and return a copy of its device record."""
        if not self.validate(token):
            return None
        parsed = self._parse(token)
        if parsed is None:
            return None
        with self._lock:
            dev = self._devices.get(parsed[0])
            if dev is None or dev.get("revoked"):
                return None
            out = dict(dev)
            out["capabilities"] = list(dev.get("capabilities") or [])
            return out

    def device_for_grant_id(self, grant_id: str) -> dict | None:
        gid = str(grant_id or "").strip()
        if not gid:
            return None
        with self._lock:
            for dev in self._devices.values():
                if str(dev.get("grant_id") or "") == gid:
                    out = dict(dev)
                    out["capabilities"] = list(dev.get("capabilities") or [])
                    return out
        return None

    def grant_is_valid(self, device: dict | None,
                       now: float | None = None) -> bool:
        return grant_is_valid(device, now)

    def grant_for_device(self, device_id: str) -> dict | None:
        dev = self.get_device(device_id)
        if dev is None or dev.get("revoked"):
            return None
        return self._grant_snapshot(dev)

    def grant_for(self, token: str) -> dict | None:
        dev = self.device_for_token(token)
        if dev is None:
            return None
        return self._grant_snapshot(dev)

    def _parse(self, token: str) -> tuple[str, str, str] | None:
        parts = str(token or "").split(".")
        if len(parts) != 3:
            return None
        return parts[0], parts[1], parts[2]

    def _prune_revoked_locked(self, now: float) -> None:
        expired = [tid for tid, exp in self._revoked.items() if exp <= now]
        for tid in expired:
            self._revoked.pop(tid, None)
        if len(self._revoked) > 16384:
            overflow = len(self._revoked) - 16384
            earliest = sorted(self._revoked.items(), key=lambda item: item[1])
            for tid, _ in earliest[:overflow]:
                self._revoked.pop(tid, None)

    def _prune_devices_locked(self, now: float) -> None:
        limit = self.DEVICE_REGISTRY_MAX
        if len(self._devices) <= limit:
            return
        for did in list(self._devices):
            if len(self._devices) <= limit:
                break
            dev = self._devices.get(did) or {}
            if dev.get("revoked") or int(dev.get("expires_at") or 0) <= now:
                self._devices.pop(did, None)
        while len(self._devices) > limit:
            self._devices.popitem(last=False)

    def validate(self, token: str) -> bool:
        parsed = self._parse(token)
        if parsed is None:
            return False
        token_id, expiry_s, sig = parsed
        try:
            expiry = int(expiry_s)
        except ValueError:
            return False
        # compare_digest() refuses non-ASCII strings: an attacker-controlled
        # header value must answer a clean 401, never an unhandled 500
        # TypeError (same fail-closed pattern as daemon.py's bearer check).
        if not sig.isascii():
            return False
        if not hmac.compare_digest(self._sign(token_id, expiry_s), sig):
            return False
        now = time.time()
        if now > expiry:
            return False
        with self._lock:
            revoked_at = self._revoked.get(token_id)
            if revoked_at is not None:
                if revoked_at > now:
                    return False
                self._revoked.pop(token_id, None)
            device = self._devices.get(token_id)
            if device is not None:
                if device.get("revoked"):
                    return False
                device["last_seen"] = int(now)
        return True

    def csrf_for(self, token: str) -> str:
        """The CSRF value bound to a valid token (empty when malformed)."""
        parsed = self._parse(token)
        if parsed is None or not self.validate(token):
            return ""
        return self._csrf_for(parsed[0])

    def validate_csrf(self, token: str, csrf: str | None) -> bool:
        if not self.validate(token):
            return False
        parsed = self._parse(token)
        if parsed is None:
            return False
        expected = self._csrf_for(parsed[0])
        return hmac.compare_digest(expected.encode("utf-8"),
                                   str(csrf or "").encode("utf-8"))

    def _revoke_id_locked(self, token_id: str, expiry: int,
                          now: float) -> None:
        self._prune_revoked_locked(now)
        if expiry > now:
            self._revoked[token_id] = float(expiry)
        device = self._devices.get(token_id)
        if device is not None:
            device["revoked"] = True
            device["revoked_at"] = int(now)
            # Revoking the device kills its grant immediately as well.
            device["grant_revoked"] = True
            device["capabilities"] = []
            device["read_only"] = True

    def revoke(self, token: str) -> bool:
        parsed = self._parse(token)
        if parsed is None:
            return False
        token_id, expiry_s, _sig = parsed
        try:
            expiry = int(expiry_s)
        except ValueError:
            return False
        now = time.time()
        with self._lock:
            self._revoke_id_locked(token_id, expiry, now)
        return True

    def revoke_device(self, device_id: str) -> bool:
        """Revoke a paired device by its id (token id). Returns False if unknown."""
        did = str(device_id or "").strip()
        if not did:
            return False
        now = time.time()
        with self._lock:
            device = self._devices.get(did)
            if device is None:
                return False
            self._revoke_id_locked(did, int(device.get("expires_at") or 0), now)
        return True

    def device_id_for_token(self, token: str) -> str:
        parsed = self._parse(token)
        return parsed[0] if parsed is not None else ""

    def list_devices(self) -> list[dict]:
        """Bounded device registry with computed active/revoked flags."""
        now = time.time()
        with self._lock:
            self._prune_devices_locked(now)
            devices: list[dict] = []
            for did, dev in self._devices.items():
                revoked = bool(dev.get("revoked"))
                expires_at = int(dev.get("expires_at") or 0)
                active = (not revoked and expires_at > now
                          and did not in self._revoked)
                preset = str(dev.get("preset") or PRESET_VIEW_ONLY)
                if preset not in GRANT_PRESETS:
                    preset = PRESET_VIEW_ONLY
                preset_label = str(
                    dev.get("preset_label")
                    or GRANT_PRESETS[preset]["label"])
                devices.append({
                    "id": did,
                    "name": str(dev.get("name") or "Paired device"),
                    "created_at": int(dev.get("created_at") or 0),
                    "last_seen": int(dev.get("last_seen") or 0),
                    "expires_at": expires_at,
                    "read_only": bool(dev.get("read_only",
                                             preset == PRESET_VIEW_ONLY)),
                    "revoked": revoked,
                    "active": active,
                    "preset": preset,
                    "preset_label": preset_label,
                    "grant_id": str(dev.get("grant_id") or ""),
                    "grant_issued_at": int(dev.get("grant_issued_at") or 0),
                    "grant_expires_at": int(dev.get("grant_expires_at") or 0),
                    "capabilities": list(dev.get("capabilities") or []),
                    "project_id": str(dev.get("project_id") or ""),
                    "session_id": str(dev.get("session_id") or ""),
                    "legacy_write": bool(dev.get("legacy_write", False)),
                    "explicit_grant": bool(dev.get("explicit_grant", False)),
                    "grant": self._grant_snapshot(dev),
                })
        return devices

    def active_count(self) -> int:
        return sum(1 for device in self.list_devices() if device.get("active"))


# -----------------------------------------------------------------------------
# pairing
# -----------------------------------------------------------------------------

class PairingManager:
    """One-time 6-digit numeric pairing codes exchanged for a signed token."""

    def __init__(self, token_store: RemoteTokenStore, *,
                 code_ttl_s: float = PAIRING_CODE_TTL_S,
                 code_length: int = PAIRING_CODE_LENGTH,
                 token_ttl_s: int = DEFAULT_TOKEN_TTL_S) -> None:
        self._token_store = token_store
        self._code_ttl = float(code_ttl_s)
        self._code_length = int(code_length)
        self._token_ttl_s = int(token_ttl_s)
        self._code: str | None = None
        self._code_expires = 0.0
        self._consumed_code: str | None = None
        self._consumed_expires = 0.0
        self._lock = threading.Lock()

    def issue_code_meta(self) -> dict:
        """Issue a fresh numeric code and return code + expiry metadata."""
        code = "".join(secrets.choice(_PAIRING_ALPHABET)
                       for _ in range(self._code_length))
        now = time.time()
        expires_at = now + self._code_ttl
        with self._lock:
            self._code = code
            self._code_expires = expires_at
        return {
            "code": code,
            "expires_at": expires_at,
            "ttl_s": int(self._code_ttl),
            "expires_in": max(0, int(expires_at - now)),
        }

    def issue_code(self) -> str:
        return self.issue_code_meta()["code"]

    def current_code(self) -> str | None:
        with self._lock:
            if self._code is not None and time.time() <= self._code_expires:
                return self._code
            return None

    @staticmethod
    def _normalize(code) -> str:
        return str(code or "").strip()

    def verify_code(self, code: str) -> bool:
        supplied = self._normalize(code)
        # compare_digest() refuses non-ASCII strings: a unicode "code" must be
        # a clean rejection (403 invalid), never an unhandled 500 TypeError
        # (same fail-closed pattern as daemon.py's bearer check).
        if not supplied.isascii():
            return False
        with self._lock:
            ok = (
                self._code is not None
                and time.time() <= self._code_expires
                and hmac.compare_digest(self._code, supplied)
            )
            if ok:
                self._consumed_code = self._code
                self._consumed_expires = self._code_expires
                self._code = None          # single-use: consumed
        return ok

    def code_status(self, code: str) -> str:
        """Why a supplied code is not usable: ``"valid"``, ``"expired"``,
        ``"consumed"`` (already used once) or ``"invalid"``."""
        supplied = self._normalize(code)
        # Non-ASCII input can never match a numeric code: reject it cleanly
        # instead of letting compare_digest() raise a 500 TypeError.
        if not supplied.isascii():
            return "invalid"
        with self._lock:
            if self._code is not None:
                if time.time() > self._code_expires:
                    return "expired"
                if hmac.compare_digest(self._code, supplied):
                    return "valid"
                return "invalid"
            if (self._consumed_code is not None
                    and hmac.compare_digest(self._consumed_code, supplied)):
                return "consumed"
            return "invalid"

    def pair(self, code: str, device_name: str | None = None) -> dict | None:
        if not self.verify_code(code):
            return None
        try:
            return self._token_store.issue(self._token_ttl_s,
                                           device_name=device_name)
        except TypeError:
            return self._token_store.issue(self._token_ttl_s)


# -----------------------------------------------------------------------------
# the remote manager (auth / rate-limit / read-only gate)
# -----------------------------------------------------------------------------

def _client_ip(handler) -> str:
    try:
        return str(handler.client_address[0])
    except Exception:
        return "unknown"


class RemoteManager:
    """Owns pairing, tokens, rate limiters and the request gate."""

    def __init__(self, *, token_ttl_s: int = DEFAULT_TOKEN_TTL_S,
                 read_only: bool = True,
                 token_store: RemoteTokenStore | None = None,
                 pairing: PairingManager | None = None,
                 secure: bool = False) -> None:
        self.token_store = token_store or RemoteTokenStore(
            default_ttl_s=token_ttl_s)
        self.pairing = pairing or PairingManager(
            self.token_store, token_ttl_s=token_ttl_s)
        self.pair_limiter = RateLimiter(
            PAIRING_RATE_CAPACITY, PAIRING_RATE_CAPACITY / PAIRING_RATE_WINDOW_S)
        self.api_limiter = RateLimiter(
            API_RATE_CAPACITY, API_RATE_CAPACITY / API_RATE_WINDOW_S)
        self.static_limiter = RateLimiter(
            STATIC_RATE_CAPACITY, STATIC_RATE_CAPACITY / STATIC_RATE_WINDOW_S)
        self.read_only = bool(read_only)
        self.secure = bool(secure)
        try:
            self.token_store.read_only_default = self.read_only
        except Exception:
            pass
        # Network announcement metadata (configured by run_remote).
        self.bind_host: str | None = None
        self.port = 8756
        self.scheme = "https" if self.secure else "http"
        self.relay = None                 # legacy attr; dead HMAC path removed (W049)
        self._local = threading.local()   # per-request validated token
        self._permission_receipts: "OrderedDict[str, tuple[str, float]]" = OrderedDict()
        self._receipt_lock = threading.Lock()
        # WP-91001 Part B: action revision fencing, replay stores and host lock.
        self._revision_lock = threading.RLock()
        self.revision = 1
        self._mutation_lock = self._revision_lock
        self.host_locked = False
        self._nonce_lock = threading.Lock()
        self._issued_nonces: "OrderedDict[str, tuple[str, object, float]]" = OrderedDict()
        self._consumed_nonces: "OrderedDict[str, float]" = OrderedDict()
        self._consumed_requests: "OrderedDict[str, float]" = OrderedDict()

    # -- WP-91001 Part B: revisions, host lock, nonces, binding ---------------
    def current_revision(self) -> int:
        with self._revision_lock:
            return int(self.revision)

    def bump_revision(self) -> int:
        with self._revision_lock:
            self.revision = int(self.revision) + 1
            return int(self.revision)

    def set_host_locked(self, locked: bool) -> bool:
        self.host_locked = bool(locked)
        return self.host_locked

    def is_host_locked(self) -> bool:
        return bool(getattr(self, "host_locked", False))

    def _prune_nonces_locked(self, now: float) -> None:
        for store in (self._issued_nonces, self._consumed_nonces,
                      self._consumed_requests):
            stale = [k for k, v in store.items()
                     if now - (v[2] if isinstance(v, tuple) and len(v) == 3
                               else v) > _ACTION_BINDING_TTL_S]
            for key in stale:
                store.pop(key, None)
            while len(store) > _ACTION_BINDING_CAPACITY:
                store.popitem(last=False)

    def issue_nonce(self, request_id, revision=None) -> str:
        """Issue a bounded single-use nonce bound to request_id/revision."""
        nonce = "nonce-" + secrets.token_urlsafe(24)
        now = time.monotonic()
        try:
            rev = int(revision) if revision is not None else None
        except (TypeError, ValueError):
            rev = None
        with self._nonce_lock:
            self._issued_nonces[nonce] = (str(request_id or ""), rev, now)
            self._prune_nonces_locked(now)
        return nonce

    @staticmethod
    def _coerce_revision(value) -> int | None:
        if isinstance(value, bool):
            return None
        if isinstance(value, int):
            return value
        if isinstance(value, float) and value.is_integer():
            return int(value)
        text = str(value or "").strip()
        if not text:
            return None
        try:
            return int(text, 10)
        except ValueError:
            return None

    def _binding_fields(self, body, headers) -> dict:
        body = body if isinstance(body, dict) else {}
        def _first(keys, header):
            for key in keys:
                if key in body and body.get(key) not in (None, ""):
                    return body.get(key)
            return _header_value(headers, header)
        return {
            "revision": _first(("revision", "current_revision"),
                               ACTION_REVISION_HEADER),
            "request_id": _first(("request_id",),
                                 ACTION_REQUEST_ID_HEADER),
            "device_grant_id": _first(("device_grant_id", "grant_id"),
                                      ACTION_GRANT_ID_HEADER),
            "nonce": _first(("nonce",), ACTION_NONCE_HEADER),
        }

    def _binding_consumed(self, request_id: str, nonce: str) -> tuple[bool, bool]:
        now = time.monotonic()
        with self._nonce_lock:
            self._prune_nonces_locked(now)
            return (request_id in self._consumed_requests,
                    nonce in self._consumed_nonces)

    def _consume_binding(self, request_id: str, nonce: str) -> None:
        now = time.monotonic()
        with self._nonce_lock:
            self._consumed_requests[request_id] = now
            self._consumed_requests.move_to_end(request_id)
            self._consumed_nonces[nonce] = now
            self._consumed_nonces.move_to_end(nonce)
            self._prune_nonces_locked(now)

    @staticmethod
    def _headers_from(handler_or_headers):
        if handler_or_headers is None:
            return {}
        if hasattr(handler_or_headers, "headers"):
            return handler_or_headers.headers
        return handler_or_headers

    def check_mutation_binding(self, handler_or_headers, path: str,
                               body: dict | None = None
                               ) -> tuple[int, dict] | None:
        """Validate and consume (revision, request_id, device_grant_id, nonce).

        Called once for every mutating mobile action (except permission, which
        validates its own binding inside handle_permission). Returns None on
        success after consuming the request id + nonce and bumping revision.
        """
        path_only = urlparse(str(path or "")).path
        if path_only in ("/api/remote/permission", "/api/remote/revoke",
                         "/api/remote/pair") \
                or path_only in self._MANAGEMENT_PATHS:
            return None
        headers = self._headers_from(handler_or_headers)
        token = getattr(self._local, "token", "") or ""
        if not token and hasattr(handler_or_headers, "headers"):
            token = (self._bearer(handler_or_headers)
                     or self._cookie_token(handler_or_headers))
        if not token and headers is not None:
            auth = _header_value(headers, "Authorization")
            if auth.lower().startswith("bearer "):
                token = auth[7:].strip()
            if not token:
                cookie = _header_value(headers, "Cookie")
                for item in cookie.split(";"):
                    name, sep, value = item.strip().partition("=")
                    if sep and name == PAIRING_COOKIE_NAME:
                        token = value
                        break
        if not token:
            token = getattr(self._local, "token", "") or ""
        device = self.token_store.device_for_token(token) if token else None
        if token and device is None:
            return 403, {"ok": False,
                         "detail": "device grant expired or revoked"}
        if device is None:
            return 401, {"ok": False, "detail": "authorization required"}
        if self.is_host_locked():
            return 403, {
                "ok": False,
                "locked": True,
                "host_locked": True,
                "detail": ("the host is locked; mobile mutating controls are "
                           "disabled until host state is confirmed"),
            }
        # Legacy --remote-write pairing with no explicit grant keeps the old
        # unbound remote-write behavior for backwards compatibility.
        if (bool(device.get("legacy_write"))
                and not bool(device.get("explicit_grant"))
                and not self.read_only):
            return None

        raw = self._binding_fields(body, headers)
        missing = [key for key in ("revision", "request_id",
                                   "device_grant_id", "nonce")
                   if raw.get(key) in (None, "")]
        if missing:
            return 400, {
                "ok": False,
                "binding_required": True,
                "missing": missing,
                "detail": ("missing mutation binding: "
                           + ", ".join(missing)
                           + " (revision, request_id, device_grant_id, nonce)"),
            }
        revision = self._coerce_revision(raw.get("revision"))
        if revision is None:
            return 400, {"ok": False, "binding_invalid": True,
                         "detail": f"invalid revision {raw.get('revision')!r}"}
        request_id = str(raw.get("request_id") or "").strip()
        grant_id = str(raw.get("device_grant_id") or "").strip()
        nonce = str(raw.get("nonce") or "").strip()
        with self._mutation_lock:
            current = int(self.revision)
            if revision != current:
                return 409, {
                    "ok": False,
                    "stale": True,
                    "stale_revision": True,
                    "current_revision": current,
                    "detail": (f"stale revision {revision}: host is at "
                               f"revision {current}"),
                }
            fresh = self.token_store.get_device(device.get("id") or "") \
                or device
            if not self.token_store.grant_is_valid(fresh, time.time()):
                return 403, {"ok": False,
                             "detail": "device grant expired or revoked"}
            if grant_id != str(fresh.get("grant_id") or ""):
                return 403, {
                    "ok": False,
                    "detail": ("device grant does not match this action "
                               "(revoked or superseded grant)"),
                }
            req_used, nonce_used = self._binding_consumed(request_id, nonce)
            if req_used:
                return 409, {
                    "ok": False,
                    "already_consumed": True,
                    "detail": (f"request {request_id!r} has already been "
                               "consumed"),
                }
            if nonce_used:
                return 403, {
                    "ok": False,
                    "replay": True,
                    "detail": f"replayed nonce {nonce!r}",
                }
            self._consume_binding(request_id, nonce)
            self.bump_revision()
        return None

    def configure_network(self, *, host: str | None = None,
                          port: int | None = None,
                          scheme: str | None = None) -> None:
        """Record the bound address/port/scheme for address discovery."""
        if host is not None:
            self.bind_host = str(host)
        if port is not None:
            self.port = int(port)
        if scheme is not None:
            self.scheme = str(scheme)
        elif self.secure:
            self.scheme = "https"

    def addresses(self) -> list[dict]:
        return detect_addresses(self.port, scheme=self.scheme,
                                bind_host=self.bind_host)

    # -- W049: bounded permission-decision receipts --------------------------
    def _receipt_lookup(self, request_id: str) -> str | None:
        """Return the recorded decision for `request_id`, or None.

        Receipts are bounded by count and TTL; an expired entry is removed."""
        now = time.monotonic()
        with self._receipt_lock:
            entry = self._permission_receipts.get(request_id)
            if entry is None:
                return None
            decision, stamp = entry
            if now - stamp > PERMISSION_RECEIPT_TTL_S or now < stamp:
                self._permission_receipts.pop(request_id, None)
                return None
            self._permission_receipts.move_to_end(request_id)
            return decision

    def _receipt_store(self, request_id: str, decision: str) -> None:
        with self._receipt_lock:
            self._permission_receipts[request_id] = (decision, time.monotonic())
            self._permission_receipts.move_to_end(request_id)
            while len(self._permission_receipts) > PERMISSION_RECEIPT_CAPACITY:
                self._permission_receipts.popitem(last=False)

    def _is_api_path(self, path: str) -> bool:
        return (path.startswith("/api/")
                or path == "/events"
                or path.startswith("/api/events")
                or path.startswith("/preview/"))

    def _bearer(self, handler) -> str:
        auth = handler.headers.get("Authorization") or ""
        if auth.lower().startswith("bearer "):
            return auth[7:].strip()
        return ""

    def _cookie_token(self, handler) -> str:
        """The pairing-session token from the ``pedacito_pair`` cookie, if any."""
        cookie = handler.headers.get("Cookie") or ""
        for item in cookie.split(";"):
            name, sep, value = item.strip().partition("=")
            if sep and name == PAIRING_COOKIE_NAME:
                return value
        return ""

    def _pair_cookie(self, token: str) -> str:
        """The ``Set-Cookie`` value minted alongside a successful pairing: the
        signed bearer token over an HttpOnly, SameSite=Strict cookie (Secure on
        TLS) so EventSource and the preview iframe can authenticate (W046)."""
        parts = [f"{PAIRING_COOKIE_NAME}={token}", "HttpOnly", "Path=/",
                 "SameSite=Strict"]
        if self.secure:
            parts.append("Secure")
        return "; ".join(parts)

    def take_cookie(self) -> str:
        """Return and clear the pairing cookie pending on this request thread."""
        cookie = getattr(self._local, "set_cookie", "")
        self._local.set_cookie = ""
        return cookie

    _MANAGEMENT_PATHS = frozenset({
        "/api/remote/pair-code",
        "/api/remote/devices",
        "/api/remote/revoke-device",
        "/api/remote/grant-device",
    })

    # Hard-forbidden mutating routes for ANY mobile companion grant. Matched
    # by normalized path prefix/exact so no preset or capability override can
    # ever reach credential/policy/budget/config/shell/project destruction.
    _FORBIDDEN_ROUTE_PREFIXES = (
        "/api/runner/exec",
        "/api/runner/start",
        "/api/runner/shell",
        "/api/settings/credentials",
        "/api/settings/policy",
        "/api/settings/budget",
        "/api/settings/set",
        "/api/settings/raw",
        "/api/settings/trust",
        "/api/settings/setup",
        "/api/settings/reset",
        "/api/settings/autotune",
        "/api/settings/models",
        "/api/settings/profile",
        "/api/settings/profiles",
        "/api/settings/discover",
        "/api/settings/scan",
        "/api/providers",
        "/api/mcp/servers",
        "/api/update",
        "/api/shutdown",
        "/api/project",
        "/api/restore",
        "/api/undo",
        "/api/deps/install",
        "/api/rules",
        "/api/security",
        "/api/models",
    )
    _FORBIDDEN_ROUTE_EXACT = frozenset({
        "/api/shutdown",
        "/api/undo",
        "/api/restore",
        "/api/update/restart",
    })

    # Route -> capability group for non-view-only device grants.
    _ROUTE_CAPABILITIES = {
        "/api/stop": ("pause", "stop"),
        "/api/control": ("pause", "stop"),
        "/api/runner/stop": ("pause", "stop"),
        "/api/review/decide": ("approve_diff", "reject_diff"),
        "/api/run": ("followup_prompt",),
        "/api/ask": ("followup_prompt",),
        "/api/chat": ("followup_prompt",),
        "/api/auto": ("followup_prompt",),
        "/api/steer": ("followup_prompt",),
        "/api/remote/permission": ("approve_permission", "reject_permission"),
    }

    @classmethod
    def _is_forbidden_route(cls, path: str) -> bool:
        norm = str(path or "").strip().rstrip("/").lower() or "/"
        if norm in cls._FORBIDDEN_ROUTE_EXACT:
            return True
        return any(norm == prefix or norm.startswith(prefix + "/")
                   or norm.startswith(prefix)
                   for prefix in cls._FORBIDDEN_ROUTE_PREFIXES)

    def guard(self, handler, method: str) -> tuple[int, dict] | None:
        """The remote request gate. ``None`` = allowed (continue dispatch)."""
        path = urlparse(handler.path).path
        ip = _client_ip(handler)
        self._local.token = ""
        self._local.set_cookie = ""
        self._local.local_admin = False
        self._local.headers = getattr(handler, "headers", {}) or {}
        self._local.binding_checked = False
        if path == "/api/remote/pair":
            if not self.pair_limiter.allow(ip):
                return 429, {"ok": False, "detail": "too many pairing attempts"}
            return None
        if path == "/api/remote/probe":
            # Public remote-mode probe for the PWA shell (active/read_only
            # only; never exposes tokens, devices, codes or project data).
            if not self.api_limiter.allow(ip):
                return 429, {"ok": False, "detail": "rate limit exceeded"}
            return None
        # Pairing-code/device management is loopback-local-admin ONLY. A
        # remote (non-loopback) client can never mint codes or enumerate /
        # revoke other devices, even with a valid bearer token.
        if path in self._MANAGEMENT_PATHS:
            if not is_loopback_address(ip):
                return 403, {
                    "ok": False,
                    "detail": ("pairing and device management is only "
                               "available from the local machine"),
                }
            if not self.api_limiter.allow(ip):
                return 429, {"ok": False, "detail": "rate limit exceeded"}
            self._local.local_admin = True
            return None
        if not self._is_api_path(path):
            # Public static shell + SW precache: own generous bucket, never
            # charged to (or blocked by) the 120/min API quota.
            if not self.static_limiter.allow(ip):
                return 429, {"ok": False, "detail": "rate limit exceeded"}
            return None
        if not self.api_limiter.allow(ip):
            return 429, {"ok": False, "detail": "rate limit exceeded"}
        token = self._bearer(handler)
        if not token:
            # EventSource and the preview iframe cannot set headers; they carry
            # the pairing-session cookie instead (W046).
            token = self._cookie_token(handler)
        if not token or not self.token_store.validate(token):
            return 401, {"ok": False, "detail": "authorization required"}
        self._local.token = token
        if method == "GET":
            return None
        csrf = handler.headers.get("X-Pedacito-CSRF")
        if not self.token_store.validate_csrf(token, csrf):
            return 403, {"ok": False,
                         "detail": "missing or mismatched CSRF token"}

        # Allow self-revocation unconditionally (Plan 02 view-only escape hatch
        # and instant-revocation control for every preset).
        if method == "POST" and path == "/api/remote/revoke":
            return None

        device = self.token_store.device_for_token(token)
        if device is None:
            return 403, {"ok": False,
                         "detail": "device grant expired or revoked"}
        preset = str(device.get("preset") or PRESET_VIEW_ONLY)
        if preset not in GRANT_PRESETS:
            preset = PRESET_VIEW_ONLY
        legacy_write = (bool(device.get("legacy_write"))
                        and not bool(device.get("explicit_grant")))
        is_legacy = legacy_write and not self.read_only

        # Plan 02 exact behavior for View Only: every mutation except
        # /api/remote/revoke is a read-only 403 (NEVER leaked as forbidden).
        if preset == PRESET_VIEW_ONLY and not is_legacy:
            if method == "POST" and path == "/api/remote/permission":
                return 403, {
                    "ok": False,
                    "detail": ("the remote session is read-only: "
                               "permission responses are disabled"),
                }
            return 403, {"ok": False,
                         "detail": "the remote session is read-only"}

        # Host lock: disable all mutating mobile controls until host state is
        # confirmed (never queue offline approvals/mutations).
        if self.is_host_locked():
            return 403, {
                "ok": False,
                "locked": True,
                "host_locked": True,
                "detail": ("the host is locked; mobile mutating controls are "
                           "disabled until host state is confirmed"),
            }

        # Explicit non-view-only device grant: grant expiry/revocation check
        # precedes the forbidden/capability map (per the guard contract order).
        if not is_legacy \
                and not self.token_store.grant_is_valid(device, time.time()):
            return 403, {"ok": False,
                         "detail": "device grant expired or revoked"}

        # Hard-forbidden scope for ANY mobile grant/legacy pairing.
        if self._is_forbidden_route(path):
            return 403, {
                "ok": False,
                "forbidden": True,
                "detail": (f"forbidden: {path} is never allowed from a "
                           "mobile companion grant"),
            }

        if is_legacy:
            # Legacy --remote-write pairing without any explicit grant keeps
            # the historical mutation behavior (except hard-forbidden above).
            return None

        # Route capability map.
        caps = set(device.get("capabilities") or [])
        if path in ("/api/stop", "/api/control", "/api/runner/stop"):
            required = ("pause", "stop")
            if not any(cap in caps for cap in required):
                return 403, {
                    "ok": False,
                    "detail": "this action is not permitted by the device grant",
                }
        elif path == "/api/review/decide":
            if not any(cap in caps
                       for cap in ("approve_diff", "reject_diff")):
                return 403, {
                    "ok": False,
                    "detail": "this action is not permitted by the device grant",
                }
        elif path in ("/api/run", "/api/ask", "/api/chat",
                      "/api/auto", "/api/steer"):
            if "followup_prompt" not in caps:
                return 403, {
                    "ok": False,
                    "detail": "this action is not permitted by the device grant",
                }
        elif path == "/api/remote/permission":
            if not any(cap in caps
                       for cap in ("approve_permission",
                                   "reject_permission")):
                return 403, {
                    "ok": False,
                    "detail": "this action is not permitted by the device grant",
                }
        else:
            return 403, {
                "ok": False,
                "detail": "this action is not permitted by the device grant",
            }

        # For the real HTTP handler, binding fields in the JSON body take
        # precedence over headers, so validation waits for _call (after the
        # body is parsed). Direct guard() calls with a stand-in handler have
        # no body to parse: validate header-supplied binding here.
        if path != "/api/remote/permission" \
                and not hasattr(handler, "command"):
            header_binding = self._binding_fields({}, self._local.headers)
            if any(header_binding.get(key) not in (None, "")
                   for key in ("revision", "request_id",
                               "device_grant_id", "nonce")):
                failure = self.check_mutation_binding(
                    handler, path, None)
                if failure is not None:
                    return failure
                self._local.binding_checked = True
        return None

    # -- remote endpoints (called with the body already parsed as JSON) ------

    def handle_pair(self, body: dict) -> tuple[int, dict]:
        body = body or {}
        code = str(body.get("code") or "").strip()
        if not code:
            return 400, {"ok": False, "detail": "a pairing code is required"}
        device_name = body.get("device_name") or body.get("name")
        try:
            issued = self.pairing.pair(code, device_name=device_name)
        except TypeError:
            issued = self.pairing.pair(code)
        if issued is None:
            # W048: reject expired / reused one-time codes with clear re-pair
            # instructions (never echo the code back into shell or logs).
            status = self.pairing.code_status(code)
            detail = _PAIR_REJECT_DETAIL.get(status, _PAIR_REJECT_DETAIL["invalid"])
            return 403, {"ok": False, "detail": detail, "re_pair": True,
                         "reason": status}
        self._local.set_cookie = self._pair_cookie(issued["token"])
        preset = str(issued.get("preset") or PRESET_VIEW_ONLY)
        preset_label = str(issued.get("preset_label")
                           or GRANT_PRESETS.get(preset, {}).get("label", preset))
        caps = list(issued.get("capabilities") or [])
        grant_id = str(issued.get("grant_id") or "")
        grant_expires_at = int(issued.get("grant_expires_at")
                               or issued.get("expires_at") or 0)
        read_only = (preset == PRESET_VIEW_ONLY)
        device_id = issued.get("token_id", "")
        return 200, {"ok": True,
                     "token": issued["token"],
                     "csrf": issued["csrf"],
                     "expires_at": issued["expires_at"],
                     "ttl_s": issued["ttl_s"],
                     "device_id": device_id,
                     "read_only": read_only,
                     "preset": preset,
                     "preset_label": preset_label,
                     "grant_id": grant_id,
                     "capabilities": caps,
                     "grant_expires_at": grant_expires_at,
                     "revision": self.current_revision(),
                     "grant": {
                         "device_id": device_id,
                         "grant_id": grant_id,
                         "preset": preset,
                         "preset_label": preset_label,
                         "capabilities": caps,
                         "grant_expires_at": grant_expires_at,
                         "project_id": str(issued.get("project_id") or ""),
                         "session_id": str(issued.get("session_id") or ""),
                         "read_only": read_only,
                     }}

    def handle_pair_code(self, body: dict | None = None, *,
                         lang: str | None = None) -> tuple[int, dict]:
        """Issue a fresh 6-digit code plus address-only QR/URL payload."""
        body = body or {}
        meta = self.pairing.issue_code_meta()
        addresses = self.addresses()
        primary_url = select_primary_url(addresses, bind_host=self.bind_host)
        if not primary_url:
            addresses = detect_addresses(self.port, scheme=self.scheme,
                                         bind_host=None)
            primary_url = select_primary_url(addresses)
        from .qr_svg import svg_for
        chosen_lang = lang or body.get("lang")
        if not chosen_lang:
            try:
                from . import i18n
                chosen_lang = i18n.get_current_lang()
            except Exception:
                chosen_lang = "en"
        guidance = tls_guidance(chosen_lang, enabled=self.secure)
        return 200, {
            "ok": True,
            "code": meta["code"],
            "expires_in": meta["expires_in"],
            "expires_at": meta["expires_at"],
            "ttl_s": meta["ttl_s"],
            "addresses": addresses,
            "primary_url": primary_url,
            "manual_url": primary_url,
            "qr_svg": svg_for(primary_url),
            "read_only": self.read_only,
            "tls": guidance,
        }

    def handle_devices(self) -> tuple[int, dict]:
        devices = self.token_store.list_devices()
        active = sum(1 for d in devices if d.get("active"))
        return 200, {
            "ok": True,
            "devices": devices,
            "active_count": active,
            "read_only": self.read_only,
            "revision": self.current_revision(),
            "locked": self.is_host_locked(),
            "host_locked": self.is_host_locked(),
        }

    def handle_grant(self, body: dict) -> tuple[int, dict]:
        """Host loopback admin: assign a preset-scoped grant to a device."""
        body = body if isinstance(body, dict) else {}
        device_id = str(body.get("device_id") or body.get("id") or "").strip()
        if not device_id:
            return 400, {"ok": False, "detail": "a device_id is required"}
        existing = self.token_store.get_device(device_id)
        if existing is None or existing.get("revoked"):
            return 404, {"ok": False,
                         "detail": f"unknown device {device_id!r}"}
        raw_preset = body.get("preset")
        if raw_preset in (None, ""):
            return 400, {"ok": False, "detail": "a preset is required"}
        preset = normalize_grant_preset(raw_preset)
        if preset is None:
            return 400, {"ok": False,
                         "detail": f"unknown preset {raw_preset!r}"}
        allowed_caps = list(GRANT_PRESETS[preset]["capabilities"])
        requested_caps = None
        if "capabilities" in body and body.get("capabilities") is not None:
            raw_caps = body.get("capabilities")
            if isinstance(raw_caps, str):
                raw_items = [raw_caps]
            elif isinstance(raw_caps, (list, tuple, set, frozenset)):
                raw_items = list(raw_caps)
            else:
                return 400, {"ok": False,
                             "detail": "capabilities must be a list"}
            requested_caps = []
            for raw in raw_items:
                cap = str(raw or "").strip().lower()
                if not cap:
                    continue
                if cap in GRANT_HARD_FORBIDDEN:
                    return 403, {
                        "ok": False,
                        "forbidden": True,
                        "detail": (f"forbidden capability {cap!r} is never "
                                   "allowed from a mobile companion grant"),
                    }
                expanded = _expand_capability(cap)
                if expanded is None:
                    return 403, {
                        "ok": False,
                        "forbidden": True,
                        "detail": (f"forbidden capability {cap!r} is never "
                                   "allowed from a mobile companion grant"),
                    }
                for name in expanded:
                    if name in GRANT_HARD_FORBIDDEN \
                            or name not in allowed_caps:
                        return 403, {
                            "ok": False,
                            "forbidden": True,
                            "detail": (f"forbidden capability {name!r} is "
                                       "never allowed from a mobile "
                                       "companion grant"),
                        }
                    if name not in requested_caps:
                        requested_caps.append(name)
        project_id = body.get("project_id")
        if project_id is None:
            project_id = body.get("project")
        session_id = body.get("session_id")
        if session_id is None:
            session_id = body.get("session")
        ttl_raw = body.get("ttl_s")
        if ttl_raw is None:
            ttl_raw = body.get("ttl_seconds")
        if ttl_raw is None:
            ttl_raw = body.get("ttl")
        expires_at = body.get("expires_at")
        try:
            updated = self.token_store.set_grant(
                device_id, preset,
                capabilities=requested_caps,
                project_id=str(project_id or ""),
                session_id=str(session_id or ""),
                ttl_s=ttl_raw,
                expires_at=expires_at)
        except (ValueError, TypeError) as exc:
            return 400, {"ok": False, "detail": str(exc)}
        if updated is None:
            return 404, {"ok": False,
                         "detail": f"unknown device {device_id!r}"}
        self.bump_revision()
        public = next((d for d in self.token_store.list_devices()
                       if d.get("id") == device_id), None)
        if public is None:
            public = dict(updated)
        return 200, {
            "ok": True,
            "grant_id": str(updated.get("grant_id") or ""),
            "preset": str(updated.get("preset") or preset),
            "preset_label": str(updated.get("preset_label") or ""),
            "capabilities": list(updated.get("capabilities") or []),
            "grant_expires_at": int(updated.get("grant_expires_at") or 0),
            "project_id": str(updated.get("project_id") or ""),
            "session_id": str(updated.get("session_id") or ""),
            "device": public,
            "devices": self.token_store.list_devices(),
            "revision": self.current_revision(),
        }

    def handle_revoke_device(self, body: dict) -> tuple[int, dict]:
        body = body or {}
        device_id = str(body.get("device_id") or body.get("id") or "").strip()
        if not device_id:
            return 400, {"ok": False, "detail": "a device_id is required"}
        if not self.token_store.revoke_device(device_id):
            return 404, {"ok": False, "detail": f"unknown device {device_id!r}"}
        self.bump_revision()
        return 200, {"ok": True, "revoked": True, "device_id": device_id,
                     "revision": self.current_revision()}

    def handle_revoke(self, body: dict) -> tuple[int, dict]:
        token = getattr(self._local, "token", "") or str(
            (body or {}).get("token") or "")
        if not token:
            return 400, {"ok": False, "detail": "no token to revoke"}
        revoked = self.token_store.revoke(token)
        if revoked:
            self.bump_revision()
        return (200, {"ok": True, "revoked": True}) if revoked else \
            (400, {"ok": False, "detail": "invalid token"})

    @staticmethod
    def _gui_state():
        try:
            from .gui import server as server_mod
            state = getattr(server_mod, "STATE", None)
            if state is not None:
                return state
        except Exception:
            pass
        try:
            from .gui import core as gui_core
            return getattr(gui_core, "STATE", None)
        except Exception:
            return None

    def _handle_permission_legacy(self, body: dict) -> tuple[int, dict]:
        """The pre-Plan-03 W049 permission path (legacy/read_only=False and
        device-less direct calls). Preserved exactly for backwards compat."""
        body = body or {}
        request_id = str(body.get("request_id") or body.get("id") or "").strip()
        decision = str(body.get("decision") or "").strip().lower()
        if not request_id:
            return 400, {"ok": False, "detail": "a request_id is required"}
        if decision not in _ALLOWED_DECISIONS:
            return 400, {"ok": False,
                         "detail": f"unknown decision {decision!r}"}

        def _replay(prior: str) -> tuple[int, dict]:
            if prior == decision:
                return 200, {"ok": True, "decided": decision,
                             "idempotent": True, "receipt": True}
            return 409, {
                "ok": False,
                "conflict": True,
                "detail": (f"conflicting decision {decision!r} for request "
                           f"{request_id!r}; it was already decided as "
                           f"{prior!r}"),
            }

        prior = self._receipt_lookup(request_id)
        if prior is not None:
            return _replay(prior)

        state = self._gui_state()
        if state is None or not hasattr(state, "decide_permission"):
            return 409, {"ok": False, "detail": "no permission broker is active"}
        ok, detail = state.decide_permission(request_id, decision)
        if ok:
            self._receipt_store(request_id, decision)
            return 200, {"ok": True, "decided": decision}
        prior = self._receipt_lookup(request_id)
        if prior is not None:
            return _replay(prior)
        return 409, {"ok": ok, "detail": detail}

    def handle_permission(self, body: dict) -> tuple[int, dict]:
        body = body if isinstance(body, dict) else {}
        raw_token = getattr(self._local, "token", "") or ""
        headers = getattr(self._local, "headers", {}) or {}
        body_grant_id = str(body.get("device_grant_id")
                            or body.get("grant_id") or "").strip()
        device_context = bool(raw_token or body_grant_id)

        # No device grant context: exact legacy behavior (Plan 02/W049).
        if not device_context:
            if self.read_only:
                return 403, {
                    "ok": False,
                    "detail": ("the remote session is read-only: "
                               "permission responses are disabled"),
                }
            return self._handle_permission_legacy(body)

        # Resolve the device from the authenticated token or the supplied
        # device_grant_id (body-only direct/direct-handler checks).
        device = None
        if raw_token:
            device = self.token_store.device_for_token(raw_token)
        if device is None and body_grant_id:
            device = self.token_store.device_for_grant_id(body_grant_id)
        if device is None:
            return 403, {"ok": False,
                         "detail": "device grant expired or revoked"}

        # Legacy --remote-write device with no explicit grant keeps W049 path.
        if (bool(device.get("legacy_write"))
                and not bool(device.get("explicit_grant"))
                and not self.read_only):
            return self._handle_permission_legacy(body)

        preset = str(device.get("preset") or PRESET_VIEW_ONLY)
        if preset == PRESET_VIEW_ONLY or bool(device.get("read_only")):
            return 403, {
                "ok": False,
                "detail": ("the remote session is read-only: "
                           "permission responses are disabled"),
            }
        if self.is_host_locked():
            return 403, {
                "ok": False,
                "locked": True,
                "host_locked": True,
                "detail": ("the host is locked; mobile mutating controls are "
                           "disabled until host state is confirmed"),
            }
        if not self.token_store.grant_is_valid(device, time.time()):
            return 403, {"ok": False,
                         "detail": "device grant expired or revoked"}
        if body_grant_id and body_grant_id != str(device.get("grant_id") or ""):
            return 403, {"ok": False,
                         "detail": "device grant does not match this action"}

        # Binding fields: JSON body first, headers fallback. For the
        # permission target request_id, accept body "id" as an alias.
        raw_binding = self._binding_fields(body, headers)
        if raw_binding.get("request_id") in (None, ""):
            alt = body.get("id")
            if alt not in (None, ""):
                raw_binding["request_id"] = alt
        missing = [key for key in ("revision", "request_id",
                                   "device_grant_id", "nonce")
                   if raw_binding.get(key) in (None, "")]
        if missing:
            return 400, {
                "ok": False,
                "binding_required": True,
                "missing": missing,
                "detail": ("missing mutation binding: "
                           + ", ".join(missing)
                           + " (revision, request_id, device_grant_id, nonce)"),
            }
        revision = self._coerce_revision(raw_binding.get("revision"))
        if revision is None:
            return 400, {"ok": False, "binding_invalid": True,
                         "detail": (f"invalid revision "
                                    f"{raw_binding.get('revision')!r}")}
        request_id = str(raw_binding.get("request_id") or "").strip()
        grant_id = str(raw_binding.get("device_grant_id") or "").strip()
        nonce = str(raw_binding.get("nonce") or "").strip()
        decision = str(body.get("decision") or "").strip().lower()

        with self._mutation_lock:
            current = int(self.revision)
            if revision != current:
                return 409, {
                    "ok": False,
                    "stale": True,
                    "stale_revision": True,
                    "current_revision": current,
                    "detail": (f"stale revision {revision}: host is at "
                               f"revision {current}"),
                }
            fresh = self.token_store.get_device(device.get("id") or "") \
                or device
            if not self.token_store.grant_is_valid(fresh, time.time()):
                return 403, {"ok": False,
                             "detail": "device grant expired or revoked"}
            if grant_id != str(fresh.get("grant_id") or ""):
                return 403, {"ok": False,
                             "detail": "device grant does not match this action"}
            req_used, nonce_used = self._binding_consumed(request_id, nonce)
            if req_used:
                return 409, {
                    "ok": False,
                    "already_consumed": True,
                    "detail": (f"request {request_id!r} has already been "
                               "consumed"),
                }
            if nonce_used:
                return 403, {
                    "ok": False,
                    "replay": True,
                    "detail": f"replayed nonce {nonce!r}",
                }
            if not decision:
                return 400, {"ok": False,
                             "detail": "a decision is required"}
            if decision not in _MOBILE_ALLOWED_DECISIONS:
                return 403, {
                    "ok": False,
                    "forbidden": True,
                    "detail": (f"forbidden: decision {decision!r} is never "
                               "allowed from a mobile companion grant "
                               "(only allow_once and deny)"),
                }
            caps = set(fresh.get("capabilities") or [])
            needed = ("approve_permission" if decision == "allow_once"
                      else "reject_permission")
            if needed not in caps:
                return 403, {
                    "ok": False,
                    "detail": "this action is not permitted by the device grant",
                }
            state = self._gui_state()
            if state is None or not hasattr(state, "decide_permission"):
                return 409, {"ok": False,
                             "detail": "no permission broker is active"}
            ok, detail = state.decide_permission(request_id, decision)
            if not ok:
                return 409, {"ok": ok, "detail": detail}
            self._consume_binding(request_id, nonce)
            self._receipt_store(request_id, decision)
            new_rev = self.bump_revision()
            return 200, {
                "ok": True,
                "decided": decision,
                "revision": new_rev,
                "request_id": request_id,
            }

    def _permission_confirmation_payload(self, pending: dict,
                                         device: dict | None) -> tuple[dict, dict]:
        rev = self.current_revision()
        pid = str(pending.get("id") or pending.get("request_id") or "")
        action_summary = str(pending.get("action_summary") or "")
        detail = str(pending.get("detail") or "")
        category = str(pending.get("category") or "")
        request_text = (action_summary or detail or category)
        target_file = str(pending.get("target_file")
                          or pending.get("target_path")
                          or pending.get("path") or pending.get("file") or "")
        target_session = str(pending.get("target_session")
                             or pending.get("session_id") or "")
        diff_hunk = str(pending.get("diff_hunk")
                        or pending.get("diff_preview")
                        or pending.get("diff") or "")
        consequences = str(pending.get("consequences")
                           or pending.get("consequence")
                           or pending.get("warning") or detail or "")
        max_new_spend = pending.get("max_new_spend")
        if max_new_spend is None:
            max_new_spend = pending.get("max_spend")
        if max_new_spend is None:
            max_new_spend = pending.get("max_cost")
        if max_new_spend is None:
            max_new_spend = pending.get("cost_usd", 0)
        grant_id = str((device or {}).get("grant_id")
                       or pending.get("device_grant_id") or "")
        nonce = self.issue_nonce(pid, revision=rev)
        confirmation = {
            "request_id": pid,
            "request": request_text,
            "action_summary": action_summary,
            "detail": detail,
            "category": category,
            "target_file": target_file,
            "target_session": target_session,
            "diff_hunk": diff_hunk,
            "consequences": consequences,
            "max_new_spend": max_new_spend,
            "current_revision": rev,
            "revision": rev,
            "device_grant_id": grant_id,
            "nonce": nonce,
        }
        summary = {}
        for key, value in pending.items():
            if isinstance(value, (str, int, float, bool, type(None))):
                summary[str(key)] = value
        summary.update({
            "id": pid,
            "request_id": pid,
            "category": category,
            "action_summary": action_summary,
            "detail": detail,
            "target_file": target_file,
            "target_path": str(pending.get("target_path") or ""),
            "target_session": target_session,
            "session_id": str(pending.get("session_id") or ""),
            "diff_hunk": diff_hunk,
            "diff_preview": str(pending.get("diff_preview") or ""),
            "consequences": consequences,
            "max_new_spend": max_new_spend,
            "current_revision": rev,
            "device_grant_id": grant_id,
        })
        return confirmation, summary

    def handle_status(self) -> tuple[int, dict]:
        token = getattr(self._local, "token", "") or ""
        active = self.token_store.active_count()
        device = self.token_store.device_for_token(token) if token else None
        preset = str((device or {}).get("preset") or PRESET_VIEW_ONLY)
        if preset not in GRANT_PRESETS:
            preset = PRESET_VIEW_ONLY
        preset_label = str((device or {}).get("preset_label")
                           or GRANT_PRESETS[preset]["label"])
        grant_id = str((device or {}).get("grant_id") or "")
        capabilities = list((device or {}).get("capabilities") or [])
        grant_expires_at = int((device or {}).get("grant_expires_at") or 0)
        project_id = str((device or {}).get("project_id") or "")
        session_id = str((device or {}).get("session_id") or "")
        device_id = str((device or {}).get("id") or (token and
                        self.token_store.device_id_for_token(token)) or "")
        read_only = (bool(device.get("read_only"))
                     if device is not None else self.read_only)
        rev = self.current_revision()
        locked = self.is_host_locked()
        payload = {
            "ok": True,
            "read_only": read_only,
            "paired_devices": active,
            "devices_active": active,
            "authenticated": bool(token),
            "revision": rev,
            "current_revision": rev,
            "preset": preset,
            "preset_label": preset_label,
            "grant_id": grant_id,
            "capabilities": capabilities,
            "grant_expires_at": grant_expires_at,
            "project_id": project_id,
            "session_id": session_id,
            "device_id": device_id,
            "locked": locked,
            "host_locked": locked,
        }
        if token:
            csrf = self.token_store.csrf_for(token)
            if csrf:
                payload["csrf"] = csrf
        state = self._gui_state()
        pending = getattr(state, "pending_permission", None) \
            if state is not None else None
        if isinstance(pending, dict) and pending:
            confirmation, summary = self._permission_confirmation_payload(
                pending, device)
            payload["confirmation"] = confirmation
            payload["pending_permission"] = summary
        return 200, payload


# -----------------------------------------------------------------------------
# handler + server
# -----------------------------------------------------------------------------

class RemoteHandler:
    """A BaseHTTPRequestHandler that enforces the remote gate and reuses the
    GUI's route tables. It subclasses the GUI handler lazily (at construction
    time via a factory) so importing this module never imports the GUI."""

    @classmethod
    def make(cls, manager: RemoteManager):
        from .gui import server as server_mod

        class _RemoteHandler(server_mod._Handler):
            def __init__(self, *args, **kwargs):
                self.manager = manager
                super().__init__(*args, **kwargs)

            def _request_allowed(self, post: bool) -> bool:
                # Loopback Host/Origin guard is replaced by the remote gate;
                # only a present Host header is required here.
                return bool((self.headers.get("Host") or "").strip())

            def _post_origin_allowed(self) -> bool:
                # CSRF is enforced via Bearer + X-Pedacito-CSRF, not Origin.
                return True

            def _pre_dispatch_guard(self, method: str):
                return manager.guard(self, method)

            def _refuse_other_method(self):
                guard = manager.guard(self, getattr(self, "command", "POST"))
                self._discard_request_body()
                if guard is not None:
                    self._json(*guard)
                    return
                self._json(405, {"ok": False,
                                 "detail": "method not allowed"})

            def do_PUT(self):
                self._refuse_other_method()

            def do_PATCH(self):
                self._refuse_other_method()

            def do_DELETE(self):
                self._refuse_other_method()

            def _call(self, route, query, body) -> None:
                method = str(getattr(self, "command", "GET") or "GET").upper()
                path = urlparse(self.path).path
                if method != "GET" and path not in (
                        "/api/remote/permission", "/api/remote/revoke",
                        "/api/remote/pair",
                ) and path not in manager._MANAGEMENT_PATHS:
                    if not getattr(manager._local, "local_admin", False) \
                            and not getattr(manager._local,
                                            "binding_checked", False):
                        failure = manager.check_mutation_binding(
                            self, path, body if isinstance(body, dict) else {})
                        if failure is not None:
                            self._json(*failure)
                            return
                super()._call(route, query, body)

            def _json(self, code, obj):
                # Attach the HttpOnly pairing cookie (W046) when a pairing just
                # succeeded; the base _json path cannot add response headers.
                cookie = manager.take_cookie()
                if cookie:
                    body = json.dumps(obj, default=str).encode()
                    try:
                        self.send_response(code)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(body)))
                        self.send_header("Cache-Control", "no-store")
                        self.send_header("X-Content-Type-Options", "nosniff")
                        self.send_header("X-Frame-Options", "DENY")
                        self.send_header("Content-Security-Policy",
                                         server_mod.CSP)
                        self.send_header("Set-Cookie", cookie)
                        self.end_headers()
                        self.wfile.write(body)
                    except (BrokenPipeError, ConnectionAbortedError,
                            ConnectionResetError):
                        return
                    return
                super()._json(code, obj)

            def _events(self, query):
                """Server-Sent Events with the remote gate re-checked on every
                wake: a revoked/expired token terminates the open stream before
                any further private event is delivered (W047)."""
                token = (getattr(manager._local, "token", "")
                         or manager._bearer(self)
                         or manager._cookie_token(self))
                session_id = str((query.get("session_id") or [""])[0] or "").strip()
                if session_id:
                    target = server_mod.REGISTRY.get(session_id, create=False)
                    if target is None:
                        self._json(404, {"ok": False,
                                         "detail": f"unknown session {session_id!r}"})
                        return
                    bus = target.bus
                else:
                    bus = server_mod.STATE.bus
                try:
                    last = int(self.headers.get("Last-Event-ID")
                               or query.get("since", ["0"])[0])
                except ValueError:
                    last = 0
                self.close_connection = True

                def _revoked() -> bool:
                    return bool(token) and not manager.token_store.validate(token)

                auth_event = (b"event: auth\ndata: "
                              b"{\"detail\":\"device revoked or expired: "
                              b"re-pair required\"}\n\n")
                try:
                    self._headers(200, "text/event-stream", None)
                    self.wfile.write(b"retry: 1500\n\n")
                    self.wfile.flush()
                    while not bus.closed:
                        if _revoked():
                            self.wfile.write(auth_event)
                            self.wfile.flush()
                            return
                        # Wait up to the keepalive interval for events, but
                        # wake promptly when a token is revoked so an idle open
                        # stream terminates within a fraction of a second
                        # instead of blocking out the full 15s (W047). Each
                        # 0.05s slice re-checks revocation before emitting
                        # anything, and a closed bus returns immediately instead
                        # of spinning on `bus.wait()` returning `([], False)`.
                        events: list = []
                        resync = False
                        idle_deadline = time.monotonic() + 15.0
                        while True:
                            if getattr(bus, "closed", False):
                                return
                            events, resync = bus.wait(last, 0.05)
                            if getattr(bus, "closed", False):
                                return
                            if events or resync:
                                break
                            if _revoked():
                                break
                            if time.monotonic() >= idle_deadline:
                                break
                        if resync:
                            self.wfile.write(b"event: resync\ndata: {}\n\n")
                            self.wfile.flush()
                            return
                        # Check revocation BEFORE emitting keepalive or any
                        # event: a revocation during the wait must terminate the
                        # stream and must not leak the events just produced.
                        if _revoked():
                            self.wfile.write(auth_event)
                            self.wfile.flush()
                            return
                        if not events:
                            self.wfile.write(b": keepalive\n\n")
                            self.wfile.flush()
                            continue
                        chunk = []
                        for e in events:
                            last = e["seq"]
                            chunk.append(f"id: {e['seq']}\nevent: {e['type']}\n"
                                         f"data: {json.dumps(e, default=str)}\n\n")
                        self.wfile.write("".join(chunk).encode())
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionAbortedError,
                        ConnectionResetError, OSError, ValueError):
                    return

        return _RemoteHandler


# -----------------------------------------------------------------------------
# TLS
# -----------------------------------------------------------------------------

def _generate_self_signed(tmpdir: Path | None = None) -> tuple[Path, Path]:
    openssl = shutil.which("openssl")
    if not openssl:
        raise RemoteServerError(
            "--tls-self-signed needs openssl on PATH to mint an ephemeral "
            "certificate; pass --tls-cert/--tls-key instead")
    d = Path(tmpdir) if tmpdir is not None else Path(
        tempfile.mkdtemp(prefix="pedacito-tls-"))
    d.mkdir(parents=True, exist_ok=True)
    cert = d / "cert.pem"
    key = d / "key.pem"
    argv = [openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes",
            "-keyout", str(key), "-out", str(cert), "-days", "1",
            "-subj", "/CN=pedacito"]
    try:
        proc = subprocess.run(argv, capture_output=True, shell=False)
    except OSError as exc:
        raise RemoteServerError(f"openssl self-signed cert failed: {exc}") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or b"").decode(
            "utf-8", errors="replace")[:200]
        raise RemoteServerError(
            f"openssl self-signed cert failed: {detail}")
    return cert, key


def build_tls_context(cert: str | None, key: str | None, *,
                      self_signed: bool = False,
                      tmpdir: Path | None = None) -> ssl.SSLContext:
    """An `ssl.SSLContext` from a cert/key pair, or an ephemeral self-signed
    pair when `self_signed` is set (argv-only `openssl`, never a shell)."""
    if self_signed:
        cert_path, key_path = _generate_self_signed(tmpdir)
    else:
        if not cert or not key:
            raise RemoteServerError(
                "TLS needs both --tls-cert and --tls-key (or --tls-self-signed)")
        cert_path, key_path = Path(cert), Path(key)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))
    return ctx


# -----------------------------------------------------------------------------
# entry point
# -----------------------------------------------------------------------------

def install_routes(manager: RemoteManager) -> None:
    """Bind `manager` to the GUI server's statically registered `/api/remote/*`
    routes (idempotent; never mutates `POST_ROUTES` keys at runtime)."""
    from .gui import server as server_mod

    server_mod.REMOTE_MANAGER = manager


def run_remote(*, host: str = "127.0.0.1", port: int = 0,
               allow_remote: bool = False, tls_cert: str | None = None,
               tls_key: str | None = None, tls_self_signed: bool = False,
               insecure_lan_http: bool = False, remote_write: bool = False,
               token_ttl_s: int = DEFAULT_TOKEN_TTL_S, read_only: bool = True,
               root: str | None = None, profile: str | None = None,
               qr_out: str | None = None, lang: str | None = None) -> int:
    """Start the remote workspace server; returns a process exit code."""
    from .gui import server as server_mod
    from .local_server import LocalHTTPServer

    allowed, reason = validate_bind(
        host, allow_remote=allow_remote, tls_cert=tls_cert, tls_key=tls_key,
        tls_self_signed=tls_self_signed, insecure_lan_http=insecure_lan_http)
    if not allowed:
        print(f"serve error: {reason}", file=sys.stderr)
        return 2

    if insecure_lan_http and not is_loopback_host(host):
        print("WARNING: --insecure-lan-http exposes the workspace over the "
              "network without encryption. Use it only inside a trusted VPN "
              "or SSH tunnel.", file=sys.stderr)

    tls = bool(tls_cert or tls_key or tls_self_signed)
    ctx = build_tls_context(tls_cert, tls_key, self_signed=tls_self_signed) \
        if tls else None

    manager = RemoteManager(token_ttl_s=token_ttl_s,
                            read_only=read_only and not remote_write,
                            secure=bool(ctx))
    # Install the remote routes as closures over the manager.
    install_routes(manager)

    handler_cls = RemoteHandler.make(manager)
    srv = LocalHTTPServer((host, port), handler_cls)
    if ctx is not None:
        srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
    bound_host, bound_port = srv.server_address[:2]
    scheme = "https" if ctx is not None else "http"
    manager.configure_network(host=bound_host, port=bound_port, scheme=scheme)
    _status, pairing = manager.handle_pair_code({}, lang=lang)
    code = pairing["code"]
    primary_url = pairing["primary_url"]
    addresses = pairing.get("addresses") or []
    print(f"pedacito remote workspace at {primary_url}  (Ctrl-C to stop)",
          file=sys.stderr)
    if addresses:
        print("detected addresses:", file=sys.stderr)
        for entry in addresses:
            hostname = str(entry.get("hostname") or "")
            extra = f"  hostname: {hostname}" \
                if hostname and hostname != entry.get("address") else ""
            print(f"  [{entry.get('kind', 'lan')}] {entry.get('url', '')}"
                  f"{extra}", file=sys.stderr)
    print(f"pairing code: {code}   (6 digits, valid 5 minutes, single use)",
          file=sys.stderr)
    print(f"read-only: {'yes' if manager.read_only else 'no (--remote-write)'}",
          file=sys.stderr)
    guidance = (pairing.get("tls") or {}).get("guidance") or ""
    if guidance:
        print(f"TLS certificate guidance: {guidance}", file=sys.stderr)
    if qr_out:
        try:
            qr_path = Path(str(qr_out)).expanduser()
            qr_path.parent.mkdir(parents=True, exist_ok=True)
            qr_path.write_text(pairing.get("qr_svg") or "", encoding="utf-8")
            print(f"QR saved: {qr_path}", file=sys.stderr)
        except OSError as exc:
            print(f"warning: could not write QR SVG to {qr_out}: {exc}",
                  file=sys.stderr)
    if reason:
        print(f"note: {reason}", file=sys.stderr)

    # Open the project, mirroring gui.server.run(), so the PWA has state.
    originals = server_mod.install_tee()
    server_mod.install_runner()
    server_mod.install_permission_broker()
    try:
        if root:
            path = str(Path(root).expanduser().resolve())
            server_mod.STATE.set_root(path)
            server_mod.jobs.spawn(
                "project", "opening project",
                lambda job: server_mod.jobs.open_project(path, profile or ""))
        srv.serve_forever()
    except KeyboardInterrupt:
        print(file=sys.stderr)
    finally:
        server_mod.uninstall_permission_broker()
        server_mod.uninstall_runner()
        server_mod.uninstall_tee(originals)
        server_mod.STATE.bus.close()
        srv.shutdown()
        srv.server_close()
    return 0
