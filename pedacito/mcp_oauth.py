"""OAuth 2.1 + PKCE (S256) for MCP Streamable HTTP servers.

Pure stdlib (`hashlib`, `secrets`, `urllib`, `hmac`, `http.server`): no
third-party OAuth library. The authorization-code flow binds an ephemeral
loopback callback server (`LocalHTTPServer`), verifies the returned `state` in
constant time, and exchanges the code at the configured `token_url` with an
SSRF check and `allow_redirects=False`. Tokens live in the OS keyring under
the active instance's ``<service>-mcp-oauth`` namespace
(``"pedacito-mcp-oauth"`` for the personal identity) via `secrets_store`
(strictly lazy `keyring` import); expired tokens refresh automatically before
an MCP HTTP call.

`keyring` is imported lazily inside `TokenStore` so installs without the
optional extra never pay import cost or fail at startup; a missing keyring
backend raises `secrets_store.SecretStoreError` with an actionable hint rather
than crashing import.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler
from typing import Any, Callable

from . import security
from .local_server import LocalHTTPServer

SERVICE = "pedacito-mcp-oauth"
_TOKEN_TTL_SLACK = 30.0          # refresh this many seconds before expiry


def active_service() -> str:
    """The keyring service for MCP OAuth tokens under the active instance."""
    from . import secrets_store
    return f"{secrets_store.active_keyring_service()}-mcp-oauth"
_CALLBACK_TIMEOUT = 120.0

# The stdlib opener, captured once so `_post_form` can tell a real opener from
# a monkeypatched stand-in (tests patch `urllib.request.urlopen`).
_REAL_URLOPEN = urllib.request.urlopen


@dataclass
class OAuthToken:
    """One OAuth access/refresh token pair with expiry and scopes."""

    access_token: str
    refresh_token: str = ""
    expires_at: float = 0.0
    scopes: tuple[str, ...] = ()

    @property
    def expired(self) -> bool:
        return self.expires_at > 0 and time.time() >= self.expires_at - _TOKEN_TTL_SLACK

    def to_json(self) -> str:
        return json.dumps({
            "access_token": self.access_token,
            "refresh_token": self.refresh_token,
            "expires_at": self.expires_at,
            "scopes": list(self.scopes),
        }, ensure_ascii=True)

    @classmethod
    def from_json(cls, text: str) -> "OAuthToken | None":
        try:
            data = json.loads(text or "{}")
        except ValueError:
            return None
        if not isinstance(data, dict) or not data.get("access_token"):
            return None
        scopes = data.get("scopes") or []
        if not isinstance(scopes, list):
            scopes = []
        return cls(access_token=str(data["access_token"]),
                   refresh_token=str(data.get("refresh_token") or ""),
                   expires_at=float(data.get("expires_at") or 0.0),
                   scopes=tuple(str(s) for s in scopes if s))


def generate_pkce_pair() -> tuple[str, str]:
    """RFC 7636 S256 ``(verifier, challenge)`` from a 64-byte random value.

    The verifier is URL-safe and 43-128 chars (``secrets.token_urlsafe(64)``
    yields 86); the challenge is the unpadded base64url SHA-256 digest."""
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("utf-8")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def _constant_time_equal(a: str, b: str) -> bool:
    return hmac.compare_digest(str(a or ""), str(b or ""))


class TokenStore:
    """Persists serialized OAuth tokens via `secrets_store` (keyring), with an
    injectable backend for tests. Never writes raw tokens into the repo."""

    def __init__(self, store: Any = None):
        self._store = store

    def _account(self, account: str) -> str:
        return str(account or "").strip() or "default"

    def load(self, account: str) -> OAuthToken | None:
        text = self._read(self._account(account))
        return OAuthToken.from_json(text) if text else None

    def save(self, account: str, token: OAuthToken) -> None:
        self._write(self._account(account), token.to_json())

    def delete(self, account: str) -> None:
        self._delete(self._account(account))

    # -- backend plumbing ----------------------------------------------------
    def _read(self, account: str) -> str:
        service = active_service()
        if self._store is not None:
            fn = getattr(self._store, "get", None)
            if callable(fn):
                return str(fn(service, account) or "")
            return ""
        from . import secrets_store
        return secrets_store.get_secret(service, account)

    def _write(self, account: str, secret: str) -> None:
        service = active_service()
        if self._store is not None:
            fn = getattr(self._store, "set", None)
            if callable(fn):
                fn(service, account, secret)
                return
            return
        from . import secrets_store
        secrets_store.set_secret(service, account, secret)

    def _delete(self, account: str) -> None:
        service = active_service()
        if self._store is not None:
            fn = getattr(self._store, "delete", None)
            if callable(fn):
                fn(service, account)
                return
            return
        from . import secrets_store
        secrets_store.delete_secret(service, account)


def _post_form(url: str, data: dict, allow_hosts: tuple[str, ...] = ()) -> dict:
    """One SSRF-checked HTTPS form POST with `allow_redirects=False`.

    The token endpoint must be https, and its host must pass the DNS-rebinding
    guard (`security.resolve_checked`, which resolves the name once and judges
    EVERY returned IP). The connection is then pinned to a validated address
    (Host/SNI keep the name), and no redirect is followed. A monkeypatched
    `urllib.request.urlopen` (tests) is honoured through the same seam.
    """
    raw = str(url or "").strip()
    if not raw.lower().startswith("https://"):
        raise OAuthError(f"OAuth token endpoint must be https (got {raw!r})")
    u = urllib.parse.urlparse(raw)
    host = (u.hostname or "").strip().rstrip(".").lower()
    if not host:
        raise OAuthError(f"OAuth token endpoint has no hostname: {raw!r}")
    err, ips = security.resolve_checked(host, allow_hosts)
    if err:
        raise OAuthError(err)
    body = urllib.parse.urlencode(data).encode("utf-8")
    req = urllib.request.Request(
        raw, data=body, method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded",
                 "Accept": "application/json",
                 "User-Agent": "pedacito-mcp-oauth/1.0"})
    if urllib.request.urlopen is not _REAL_URLOPEN:
        # A test (or the sandbox story) stands in for the opener.
        def _open(request, timeout=30):
            return urllib.request.urlopen(request, timeout=timeout)
    else:
        # ARCH-07: pin the connection to the SSRF-validated IP (Host/SNI keep
        # the name) via the shared stdlib helper in `net`.
        from . import net
        host_header = net.pin_host_header(u)
        opener = net.urllib_opener(host, ips[0], host_header)

        def _open(request, timeout=30):
            return opener.open(request, timeout=timeout)
    try:
        with _open(req, 30) as resp:
            text = resp.read(65536).decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        try:
            detail = exc.read(2048).decode("utf-8", "replace")
        except Exception:
            detail = ""
        raise OAuthError(f"token endpoint returned HTTP {exc.code}: {detail[:200]}") \
            from exc
    except (urllib.error.URLError, OSError) as exc:
        raise OAuthError(f"token endpoint unreachable: {str(exc)[:200]}") from exc
    try:
        parsed = json.loads(text or "{}")
    except ValueError as exc:
        raise OAuthError(f"token endpoint returned non-JSON: {str(exc)[:200]}") from exc
    if not isinstance(parsed, dict):
        raise OAuthError("token endpoint returned an unexpected shape")
    if parsed.get("error"):
        raise OAuthError(str(parsed.get("error_description")
                             or parsed.get("error"))[:200])
    return parsed


class OAuthError(RuntimeError):
    """An OAuth flow failed (unconfigured, refused, or unreachable)."""


def _token_from_exchange(data: dict, scopes: tuple[str, ...]) -> OAuthToken:
    access = str(data.get("access_token") or "")
    if not access:
        raise OAuthError("token endpoint returned no access_token")
    refresh = str(data.get("refresh_token") or "")
    try:
        expires_in = float(data.get("expires_in") or 0.0)
    except (TypeError, ValueError):
        expires_in = 0.0
    return OAuthToken(access_token=access, refresh_token=refresh,
                      expires_at=(time.time() + expires_in) if expires_in > 0 else 0.0,
                      scopes=scopes)


def refresh_token(cfg, oauth: dict, account: str,
                  current: OAuthToken | None) -> OAuthToken | None:
    """Refresh an expired token via the refresh grant, or None when it cannot."""
    if not current or not current.refresh_token:
        return None
    token_url = str((oauth or {}).get("token_url") or "").strip()
    client_id = str((oauth or {}).get("client_id") or "").strip()
    if not token_url or not client_id:
        return None
    allow = tuple(getattr(cfg, "fetch_allowed_hosts", ()) or ())
    data = {"grant_type": "refresh_token",
            "refresh_token": current.refresh_token,
            "client_id": client_id}
    try:
        parsed = _post_form(token_url, data, allow)
    except OAuthError:
        return None
    refreshed = _token_from_exchange(parsed, current.scopes)
    refreshed.refresh_token = refreshed.refresh_token or current.refresh_token
    return refreshed


def authorize_pkce(cfg, server_name: str, oauth: dict, *,
                   token_exchange: Callable[[str, dict], dict] | None = None,
                   browser_open: Callable[[str], Any] | None = None,
                   timeout: float = _CALLBACK_TIMEOUT) -> OAuthToken:
    """Run the authorization-code + PKCE flow and return a stored token.

    Binds an ephemeral loopback callback server, opens the authorization URL in
    the browser, verifies the returned `state` in constant time, and exchanges
    the code. The resulting token is saved under `oauth.keyring_account` (or
    `server_name`)."""
    authorization_url = str((oauth or {}).get("authorization_url") or "").strip()
    token_url = str((oauth or {}).get("token_url") or "").strip()
    client_id = str((oauth or {}).get("client_id") or "").strip()
    scopes = (oauth or {}).get("scopes") or ()
    if not isinstance(scopes, (list, tuple)):
        scopes = ()
    account = str((oauth or {}).get("keyring_account") or server_name or "default")
    if not authorization_url or not token_url or not client_id:
        raise OAuthError("oauth needs client_id, authorization_url and token_url")

    # The authorization endpoint must be https: it is opened in the user's
    # browser, and an http://, file:// or javascript: URL is a redirection
    # / credential-theft vector, never a legitimate OAuth server.
    auth_scheme = urllib.parse.urlparse(authorization_url).scheme.lower()
    if auth_scheme != "https":
        raise OAuthError(
            f"OAuth authorization endpoint must be https "
            f"(got {authorization_url!r})")

    verifier, challenge = generate_pkce_pair()
    state = secrets.token_urlsafe(32)

    holder: dict[str, Any] = {"code": "", "state": "", "error": ""}
    done = threading.Event()

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            try:
                q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                holder["code"] = (q.get("code") or [""])[0]
                holder["state"] = (q.get("state") or [""])[0]
                holder["error"] = (q.get("error") or [""])[0]
                body = (b"<html><body><h1>Pedacito MCP</h1>"
                        b"<p>You may close this window.</p></body></html>")
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except Exception:
                pass
            finally:
                done.set()

        def log_message(self, *args):
            pass

    httpd = LocalHTTPServer(("127.0.0.1", 0), _Handler)
    redirect_uri = f"http://127.0.0.1:{httpd.server_address[1]}/callback"
    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": state,
    }
    if scopes:
        params["scope"] = " ".join(str(s) for s in scopes)
    sep = "&" if "?" in authorization_url else "?"
    auth_url = authorization_url + sep + urllib.parse.urlencode(params)

    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        (browser_open or webbrowser.open)(auth_url)
        if not done.wait(timeout):
            raise OAuthError("authorization timed out waiting for the callback")
    finally:
        try:
            httpd.shutdown()
        except Exception:
            pass
        try:
            httpd.server_close()
        except Exception:
            pass
        thread.join(timeout=3)

    if holder["error"]:
        raise OAuthError(f"authorization server reported: {holder['error']}")
    if not _constant_time_equal(holder["state"], state):
        raise OAuthError("OAuth state mismatch (possible CSRF); refusing token")
    if not holder["code"]:
        raise OAuthError("authorization returned no code")

    allow = tuple(getattr(cfg, "fetch_allowed_hosts", ()) or ())
    exchange = token_exchange or (lambda u, d: _post_form(u, d, allow))
    data = {"grant_type": "authorization_code",
            "code": holder["code"],
            "redirect_uri": redirect_uri,
            "client_id": client_id,
            "code_verifier": verifier}
    try:
        parsed = exchange(token_url, data)
    except OAuthError:
        raise
    except Exception as exc:
        raise OAuthError(f"token exchange failed: {exc}") from exc
    token = _token_from_exchange(parsed, tuple(str(s) for s in scopes))
    TokenStore().save(account, token)
    return token


def resolve_token(cfg, oauth: dict, server_name: str,
                  store: TokenStore | None = None) -> OAuthToken | None:
    """Load (and, when expired, refresh) the token for a server's oauth spec."""
    oauth = dict(oauth or {})
    account = str(oauth.get("keyring_account") or server_name or "default")
    store = store or TokenStore()
    try:
        token = store.load(account)
    except Exception:
        token = None
    if token is None:
        return None
    if token.expired:
        refreshed = refresh_token(cfg, oauth, account, token)
        if refreshed is not None:
            try:
                store.save(account, refreshed)
            except Exception:
                pass
            return refreshed
        return None
    return token
