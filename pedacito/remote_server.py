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
2. `PairingManager`: a one-time 8-character pairing code (5-min TTL, verified
   with constant-time `hmac.compare_digest`) exchanges at `POST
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
import secrets
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from . import channels

__all__ = [
    "PAIRING_CODE_LENGTH",
    "PAIRING_CODE_TTL_S",
    "DEFAULT_TOKEN_TTL_S",
    "MAX_TOKEN_TTL_S",
    "RateLimiter",
    "RemoteTokenStore",
    "PairingManager",
    "RemoteManager",
    "RemoteHandler",
    "RemoteServerError",
    "is_loopback_host",
    "validate_bind",
    "build_tls_context",
    "install_routes",
    "run_remote",
]

PAIRING_CODE_LENGTH = 8
PAIRING_CODE_TTL_S = 300.0
DEFAULT_TOKEN_TTL_S = 3600
MAX_TOKEN_TTL_S = 86400

PAIRING_RATE_CAPACITY = 5
PAIRING_RATE_WINDOW_S = 300.0
API_RATE_CAPACITY = 120
API_RATE_WINDOW_S = 60.0

# Unambiguous pairing alphabet: no 0/O, 1/I/L.
_PAIRING_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"

_ALLOWED_DECISIONS = ("allow", "allow_once", "allow_run", "allow_always",
                      "allow_project", "deny")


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
    """

    def __init__(self, *, secret: bytes | None = None,
                 default_ttl_s: int = DEFAULT_TOKEN_TTL_S,
                 max_ttl_s: int = MAX_TOKEN_TTL_S) -> None:
        self._secret = secret if secret is not None else secrets.token_bytes(32)
        self._default_ttl = int(default_ttl_s)
        self._max_ttl = int(max_ttl_s)
        self._revoked: dict[str, float] = {}
        self._lock = threading.Lock()

    def _sign(self, token_id: str, expiry_s: str) -> str:
        return hmac.new(self._secret,
                        f"{token_id}.{expiry_s}".encode("utf-8"),
                        hashlib.sha256).hexdigest()

    def _csrf_for(self, token_id: str) -> str:
        return hmac.new(self._secret,
                        f"csrf:{token_id}".encode("utf-8"),
                        hashlib.sha256).hexdigest()

    def issue(self, ttl_s: int | None = None) -> dict:
        ttl = int(ttl_s or self._default_ttl)
        ttl = max(1, min(ttl, self._max_ttl))
        token_id = secrets.token_urlsafe(32)
        expiry = int(time.time()) + ttl
        expiry_s = str(expiry)
        token = f"{token_id}.{expiry_s}.{self._sign(token_id, expiry_s)}"
        return {
            "token": token,
            "csrf": self._csrf_for(token_id),
            "token_id": token_id,
            "expires_at": expiry,
            "ttl_s": ttl,
        }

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

    def validate(self, token: str) -> bool:
        parsed = self._parse(token)
        if parsed is None:
            return False
        token_id, expiry_s, sig = parsed
        try:
            expiry = int(expiry_s)
        except ValueError:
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
        return True

    def validate_csrf(self, token: str, csrf: str | None) -> bool:
        if not self.validate(token):
            return False
        parsed = self._parse(token)
        if parsed is None:
            return False
        expected = self._csrf_for(parsed[0])
        return hmac.compare_digest(expected.encode("utf-8"),
                                   str(csrf or "").encode("utf-8"))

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
            self._prune_revoked_locked(now)
            if expiry > now:
                self._revoked[token_id] = float(expiry)
        return True


# -----------------------------------------------------------------------------
# pairing
# -----------------------------------------------------------------------------

class PairingManager:
    """One-time pairing codes exchanged for a short-lived signed token."""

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
        self._lock = threading.Lock()

    def issue_code(self) -> str:
        code = "".join(secrets.choice(_PAIRING_ALPHABET)
                       for _ in range(self._code_length))
        with self._lock:
            self._code = code
            self._code_expires = time.time() + self._code_ttl
        return code

    def current_code(self) -> str | None:
        with self._lock:
            if self._code is not None and time.time() <= self._code_expires:
                return self._code
            return None

    def verify_code(self, code: str) -> bool:
        supplied = str(code or "").upper()
        with self._lock:
            ok = (
                self._code is not None
                and time.time() <= self._code_expires
                and hmac.compare_digest(self._code, supplied)
            )
            if ok:
                self._code = None          # single-use: consumed
        return ok

    def pair(self, code: str) -> dict | None:
        if not self.verify_code(code):
            return None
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
                 pairing: PairingManager | None = None) -> None:
        self.token_store = token_store or RemoteTokenStore(
            default_ttl_s=token_ttl_s)
        self.pairing = pairing or PairingManager(
            self.token_store, token_ttl_s=token_ttl_s)
        self.pair_limiter = RateLimiter(
            PAIRING_RATE_CAPACITY, PAIRING_RATE_CAPACITY / PAIRING_RATE_WINDOW_S)
        self.api_limiter = RateLimiter(
            API_RATE_CAPACITY, API_RATE_CAPACITY / API_RATE_WINDOW_S)
        self.read_only = bool(read_only)
        self.relay: Any = None            # channels.PermissionRelay, if configured
        self._local = threading.local()   # per-request validated token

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

    def guard(self, handler, method: str) -> tuple[int, dict] | None:
        """The remote request gate. ``None`` = allowed (continue dispatch)."""
        path = urlparse(handler.path).path
        ip = _client_ip(handler)
        self._local.token = ""
        if path == "/api/remote/pair":
            if not self.pair_limiter.allow(ip):
                return 429, {"ok": False, "detail": "too many pairing attempts"}
            return None
        is_remote_control = path.startswith("/api/remote/")
        if not self._is_api_path(path):
            # Public static shell: rate-limited only, never requires a token.
            if not self.api_limiter.allow(ip):
                return 429, {"ok": False, "detail": "rate limit exceeded"}
            return None
        if not self.api_limiter.allow(ip):
            return 429, {"ok": False, "detail": "rate limit exceeded"}
        token = self._bearer(handler)
        if not token or not self.token_store.validate(token):
            return 401, {"ok": False, "detail": "authorization required"}
        self._local.token = token
        if method == "POST":
            csrf = handler.headers.get("X-Pedacito-CSRF")
            if not self.token_store.validate_csrf(token, csrf):
                return 403, {"ok": False,
                             "detail": "missing or mismatched CSRF token"}
            if self.read_only and not is_remote_control:
                return 403, {"ok": False,
                             "detail": "the remote session is read-only"}
        return None

    # -- remote endpoints (called with the body already parsed as JSON) ------

    def handle_pair(self, body: dict) -> tuple[int, dict]:
        code = str((body or {}).get("code") or "").strip()
        if not code:
            return 400, {"ok": False, "detail": "a pairing code is required"}
        issued = self.pairing.pair(code)
        if issued is None:
            return 403, {"ok": False, "detail": "invalid or expired pairing code"}
        return 200, {"ok": True,
                     "token": issued["token"],
                     "csrf": issued["csrf"],
                     "expires_at": issued["expires_at"],
                     "ttl_s": issued["ttl_s"]}

    def handle_revoke(self, body: dict) -> tuple[int, dict]:
        token = getattr(self._local, "token", "") or str(
            (body or {}).get("token") or "")
        if not token:
            return 400, {"ok": False, "detail": "no token to revoke"}
        revoked = self.token_store.revoke(token)
        return (200, {"ok": True, "revoked": True}) if revoked else \
            (400, {"ok": False, "detail": "invalid token"})

    def handle_permission(self, body: dict) -> tuple[int, dict]:
        body = body or {}
        request_id = str(body.get("request_id") or body.get("id") or "").strip()
        decision = str(body.get("decision") or "").strip().lower()
        if not request_id:
            return 400, {"ok": False, "detail": "a request_id is required"}
        if decision not in _ALLOWED_DECISIONS:
            return 400, {"ok": False,
                         "detail": f"unknown decision {decision!r}"}
        # A webhook-style approval carries an HMAC signature over the canonical
        # body; verify it through the relay when one is configured.
        signature = body.get("signature")
        if signature and self.relay is not None:
            canonical = channels.canonical_callback_body(request_id, decision)
            if not self.relay.verify_callback(request_id, decision,
                                              str(signature), canonical):
                return 403, {"ok": False, "detail": "invalid permission callback"}
            return 200, {"ok": True, "decided": decision}
        # Otherwise resolve a parked GUI permission prompt directly.
        from .gui import server as server_mod
        from .gui import core as gui_core
        state = getattr(server_mod, "STATE", None) or getattr(gui_core, "STATE",
                                                              None)
        if state is None or not hasattr(state, "decide_permission"):
            return 409, {"ok": False, "detail": "no permission broker is active"}
        ok, detail = state.decide_permission(request_id, decision)
        return (200, {"ok": True, "decided": decision}) if ok else \
            (409, {"ok": ok, "detail": detail})

    def handle_status(self) -> tuple[int, dict]:
        return 200, {"ok": True, "read_only": self.read_only,
                     "paired_devices": 1}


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
    """Register the `/api/remote/*` routes as closures over `manager` in the
    GUI server's shared route tables (idempotent; the closures are replaced)."""
    from .gui import server as server_mod

    server_mod.POST_ROUTES["/api/remote/pair"] = \
        lambda q, body: manager.handle_pair(body or {})
    server_mod.POST_ROUTES["/api/remote/revoke"] = \
        lambda q, body: manager.handle_revoke(body or {})
    server_mod.POST_ROUTES["/api/remote/permission"] = \
        lambda q, body: manager.handle_permission(body or {})
    server_mod.GET_ROUTES["/api/remote/status"] = \
        lambda q, body=None: manager.handle_status()


def run_remote(*, host: str = "127.0.0.1", port: int = 0,
               allow_remote: bool = False, tls_cert: str | None = None,
               tls_key: str | None = None, tls_self_signed: bool = False,
               insecure_lan_http: bool = False, remote_write: bool = False,
               token_ttl_s: int = DEFAULT_TOKEN_TTL_S, read_only: bool = True,
               root: str | None = None, profile: str | None = None) -> int:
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
                            read_only=read_only and not remote_write)
    # Wire the permission relay when channels are configured (trust-gated).
    try:
        cfg = server_mod._how_config()
        entries = list(getattr(cfg, "permission_relay_channels", None) or [])
        if entries:
            manager.relay = channels.PermissionRelay(entries, cfg)
    except Exception:
        pass

    # Install the remote routes as closures over the manager.
    install_routes(manager)

    handler_cls = RemoteHandler.make(manager)
    srv = LocalHTTPServer((host, port), handler_cls)
    if ctx is not None:
        srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
    bound_host, bound_port = srv.server_address[:2]
    scheme = "https" if ctx is not None else "http"
    display_host = "127.0.0.1" if bound_host == "0.0.0.0" else bound_host

    code = manager.pairing.issue_code()
    pairing_url = f"{scheme}://{display_host}:{bound_port}/?pair={code}"
    print(f"pedacito remote workspace at {scheme}://{display_host}:"
          f"{bound_port}/  (Ctrl-C to stop)", file=sys.stderr)
    print(f"pairing code: {code}   (valid 5 minutes, single use)",
          file=sys.stderr)
    print(f"pairing URI:  {pairing_url}", file=sys.stderr)
    print(f"read-only: {'yes' if manager.read_only else 'no (--remote-write)'}",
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
