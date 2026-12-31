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
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from pathlib import Path
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler
from typing import Any, Callable

from . import fileio, security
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

# Strict OAuth credential redaction. Every OAuthError message and token
# endpoint / metadata error passes through `redact_credentials` so a Bearer
# token, access_token, refresh_token or client_secret can never leak into a
# log, event or user-facing error string.
_SECRET_KEYS = (
    "access_token", "refresh_token", "client_secret", "id_token",
    "authorization_code", "code_verifier", "password", "token",
)
_BEARER_RE = re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/=\-]+")
_AUTH_HEADER_RE = re.compile(
    r"(?i)((?:Authorization|Proxy-Authorization)\s*[:=]\s*)([^\r\n]+)")
_KEY_VALUE_RE = re.compile(
    r"(?i)([\"']?(?:" + "|".join(_SECRET_KEYS) + r")[\"']?\s*[:=]\s*[\"']?)"
    r"([^\"'\s,&}\]]+)")
_QUERY_SECRET_RE = re.compile(
    r"(?i)([?&](?:" + "|".join(_SECRET_KEYS) + r")=)([^&\s#]+)")


def redact_credentials(text: Any) -> str:
    """Scrub OAuth credentials from arbitrary text before logging/raising."""
    raw = str(text if text is not None else "")
    if not raw:
        return raw
    out = _BEARER_RE.sub(r"\1[REDACTED]", raw)
    out = _AUTH_HEADER_RE.sub(
        lambda m: m.group(1) + (
            "Bearer [REDACTED]" if "bearer" in m.group(2).lower()
            else "[REDACTED]"), out)
    out = _KEY_VALUE_RE.sub(r"\1[REDACTED]", out)
    out = _QUERY_SECRET_RE.sub(r"\1[REDACTED]", out)
    return out


# Compatibility aliases used by callers/tests.
scrub_credentials = redact_credentials
redact = redact_credentials
redact_oauth_credentials = redact_credentials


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
    injectable backend for tests and a 0o600 file-backed fallback under the
    user state directory when keyring support is unavailable. Never writes raw
    tokens into the repo."""

    def __init__(self, store: Any = None, path: Any = None, *,
                 store_path: Any = None, state_dir: Any = None):
        self._store = store
        explicit = path if path is not None else store_path
        self._explicit_path = (Path(explicit).expanduser()
                               if explicit is not None else None)
        self._explicit_is_dir = bool(
            self._explicit_path is not None
            and ((self._explicit_path.exists()
                  and self._explicit_path.is_dir())
                 or str(explicit).endswith(("/", os.sep))))
        self._state_dir = (Path(state_dir).expanduser()
                           if state_dir is not None else None)
        self._file_lock = threading.Lock()

    def _account(self, account: str) -> str:
        return str(account or "").strip() or "default"

    def load(self, account: str) -> OAuthToken | None:
        text = self._read(self._account(account))
        return OAuthToken.from_json(text) if text else None

    def save(self, account: str, token: OAuthToken) -> None:
        self._write(self._account(account), token.to_json())

    def delete(self, account: str) -> None:
        self._delete(self._account(account))

    # -- file-backed fallback ------------------------------------------------
    def _file_path(self) -> Path:
        if self._explicit_path is not None:
            if self._explicit_is_dir:
                return self._explicit_path / "mcp_oauth_tokens.json"
            return self._explicit_path
        base = self._state_dir
        if base is None:
            try:
                from . import instance_paths
                base = Path(instance_paths.user_state_dir())
            except Exception:
                try:
                    from . import config as config_mod
                    base = Path(config_mod.USER_STATE_DIR)
                except Exception:
                    base = Path.home() / ".pedacito"
        return base / "mcp_oauth" / "tokens.json"

    @staticmethod
    def _entry_key(service: str, account: str) -> str:
        return f"{service}\x00{account}"

    def _file_read_all(self) -> dict:
        path = self._file_path()
        try:
            data = json.loads(path.read_text(encoding="utf-8") or "{}")
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _file_load(self, service: str, account: str) -> str:
        with self._file_lock:
            val = self._file_read_all().get(self._entry_key(service, account))
        return str(val or "")

    def _file_write_all(self, data: dict) -> None:
        path = self._file_path()
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            os.chmod(path.parent, 0o700)
        except OSError:
            pass
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
        payload = json.dumps(data, ensure_ascii=True, sort_keys=True)
        try:
            fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            fileio._os_replace(tmp, path)
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass

    def _file_store(self, service: str, account: str, secret: str) -> None:
        with self._file_lock:
            data = self._file_read_all()
            if secret:
                data[self._entry_key(service, account)] = str(secret)
            else:
                data.pop(self._entry_key(service, account), None)
            self._file_write_all(data)

    def _file_delete(self, service: str, account: str) -> None:
        try:
            if not self._file_path().exists():
                return
        except OSError:
            return
        with self._file_lock:
            data = self._file_read_all()
            if self._entry_key(service, account) not in data:
                return
            data.pop(self._entry_key(service, account), None)
            try:
                self._file_write_all(data)
            except OSError:
                pass

    # -- backend plumbing ----------------------------------------------------
    def _read(self, account: str) -> str:
        service = active_service()
        if self._store is not None:
            fn = getattr(self._store, "get", None)
            if callable(fn):
                return str(fn(service, account) or "")
            return ""
        try:
            from . import secrets_store
            return secrets_store.get_secret(service, account)
        except Exception:
            return self._file_load(service, account)

    def _write(self, account: str, secret: str) -> None:
        service = active_service()
        if self._store is not None:
            fn = getattr(self._store, "set", None)
            if callable(fn):
                fn(service, account, secret)
                return
            return
        try:
            from . import secrets_store
            secrets_store.set_secret(service, account, secret)
        except Exception:
            self._file_store(service, account, secret)

    def _delete(self, account: str) -> None:
        service = active_service()
        if self._store is not None:
            fn = getattr(self._store, "delete", None)
            if callable(fn):
                fn(service, account)
                return
            return
        try:
            from . import secrets_store
            secrets_store.delete_secret(service, account)
        except Exception:
            self._file_delete(service, account)
        else:
            # A previous fallback write could exist even when a keyring later
            # becomes available; keep the two backends in sync best-effort.
            try:
                self._file_delete(service, account)
            except Exception:
                pass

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
            status = int(getattr(resp, "status", 200) or 200)
            if status in (301, 302, 303, 307, 308):
                raise OAuthError("token endpoint redirect refused")
            try:
                raw_body = resp.read(65536)
            except TypeError:
                raw_body = resp.read()
            text = raw_body.decode("utf-8", "replace")
    except OAuthError:
        raise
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


def _get_json(url: str, allow_hosts: tuple[str, ...] = (), *,
              what: str = "OAuth metadata", timeout: int = 30) -> dict:
    """One SSRF-checked HTTPS JSON GET with `allow_redirects=False`.

    Mirrors `_post_form`: https only, DNS-rebinding guard
    (`security.resolve_checked`), connection pinned to the validated IP, no
    redirects followed, bounded body and redacted errors. A monkeypatched
    `urllib.request.urlopen` (tests) is honoured through the same seam.
    """
    raw = str(url or "").strip()
    if not raw.lower().startswith("https://"):
        raise OAuthError(f"{what} URL must be https (got {raw!r})")
    u = urllib.parse.urlparse(raw)
    host = (u.hostname or "").strip().rstrip(".").lower()
    if not host:
        raise OAuthError(f"{what} URL has no hostname: {raw!r}")
    err, ips = security.resolve_checked(host, allow_hosts)
    if err:
        raise OAuthError(err)
    req = urllib.request.Request(raw, method="GET", headers={
        "Accept": "application/json",
        "User-Agent": "pedacito-mcp-oauth/1.0",
    })
    if urllib.request.urlopen is not _REAL_URLOPEN:
        def _open(request, timeout=30):
            return urllib.request.urlopen(request, timeout=timeout)
    else:
        from . import net
        host_header = net.pin_host_header(u)
        opener = net.urllib_opener(host, ips[0], host_header)

        def _open(request, timeout=30):
            return opener.open(request, timeout=timeout)
    try:
        with _open(req, timeout) as resp:
            status = int(getattr(resp, "status", 200) or 200)
            if status in (301, 302, 303, 307, 308):
                raise OAuthError(f"{what} redirect refused")
            try:
                raw_body = resp.read(65536)
            except TypeError:
                raw_body = resp.read()
            text = raw_body.decode("utf-8", "replace")
    except OAuthError:
        raise
    except urllib.error.HTTPError as exc:
        try:
            detail = exc.read(2048).decode("utf-8", "replace")
        except Exception:
            detail = ""
        finally:
            try:
                exc.close()
            except Exception:
                pass
        raise OAuthError(
            redact_credentials(
                f"{what} endpoint returned HTTP {exc.code}: {detail[:200]}")
        ) from exc
    except (urllib.error.URLError, OSError) as exc:
        raise OAuthError(
            redact_credentials(f"{what} endpoint unreachable: {str(exc)[:200]}")
        ) from exc
    try:
        parsed = json.loads(text or "{}")
    except ValueError as exc:
        raise OAuthError(
            redact_credentials(f"{what} returned non-JSON: {str(exc)[:200]}")
        ) from exc
    if not isinstance(parsed, dict):
        raise OAuthError(f"{what} returned an unexpected shape")
    return parsed


def _well_known_urls(base_url: str, suffix: str,
                     *, openid: bool = False) -> list[str]:
    raw = str(base_url or "").strip()
    if not raw:
        return []
    if not raw.lower().startswith("https://"):
        raise OAuthError(
            redact_credentials(f"OAuth metadata discovery requires https "
                               f"(got {raw!r})"))
    u = urllib.parse.urlparse(raw)
    if not u.hostname:
        raise OAuthError(f"OAuth metadata discovery URL has no hostname: "
                         f"{raw!r}")
    origin = f"{u.scheme.lower()}://{u.netloc}"
    path = u.path.rstrip("/")
    out: list[str] = []
    if path:
        out.append(f"{origin}/.well-known/{suffix}{path}")
    out.append(f"{origin}/.well-known/{suffix}")
    if openid:
        if path:
            out.append(f"{origin}{path}/.well-known/openid-configuration")
        out.append(f"{origin}/.well-known/openid-configuration")
    # de-dupe preserving order
    seen = set()
    return [x for x in out if not (x in seen or seen.add(x))]


def _metadata_fetcher(fetcher: Any):
    if fetcher is None:
        return None
    if isinstance(fetcher, dict):
        def _from_map(url, allow_hosts):
            if not str(url).lower().startswith("https://"):
                raise OAuthError(
                    redact_credentials(f"OAuth metadata URL must be https "
                                       f"(got {url!r})"))
            if url not in fetcher:
                raise OAuthError(f"OAuth metadata not found: HTTP 404 ({url})")
            value = fetcher[url]
            if callable(value):
                value = value(url)
            if value is None:
                raise OAuthError(f"OAuth metadata not found: HTTP 404 ({url})")
            if not isinstance(value, dict):
                raise OAuthError("OAuth metadata returned an unexpected shape")
            return dict(value)
        return _from_map
    if callable(fetcher):
        def _from_call(url, allow_hosts):
            if not str(url).lower().startswith("https://"):
                raise OAuthError(
                    redact_credentials(f"OAuth metadata URL must be https "
                                       f"(got {url!r})"))
            try:
                value = fetcher(url, allow_hosts)
            except TypeError:
                value = fetcher(url)
            if value is None:
                raise OAuthError(f"OAuth metadata not found: HTTP 404 ({url})")
            if not isinstance(value, dict):
                raise OAuthError("OAuth metadata returned an unexpected shape")
            return dict(value)
        return _from_call
    return None


def _fetch_metadata_urls(urls: list[str], allow_hosts: tuple[str, ...],
                         fetcher: Any, what: str) -> dict:
    if not urls:
        raise OAuthError(f"{what}: no metadata URL to try")
    fn = _metadata_fetcher(fetcher)
    last: OAuthError | None = None
    for url in urls:
        try:
            if fn is not None:
                return fn(url, allow_hosts)
            return _get_json(url, allow_hosts, what=what)
        except OAuthError as exc:
            last = exc
            msg = str(exc)
            # Candidate 404/absence is expected (root vs path form); security
            # refusals propagate immediately instead of being masked.
            if "HTTP 404" in msg or "not found" in msg.lower():
                continue
            raise
    raise last or OAuthError(f"{what}: metadata not found")


def fetch_protected_resource_metadata(resource_url: str,
                                      allow_hosts: tuple[str, ...] = (),
                                      *, fetcher: Any = None) -> dict:
    """RFC 9728 protected-resource metadata for an MCP server URL."""
    urls = _well_known_urls(resource_url, "oauth-protected-resource")
    return _fetch_metadata_urls(
        urls, tuple(allow_hosts or ()), fetcher,
        "OAuth protected resource metadata")


def fetch_authorization_server_metadata(issuer_url: str,
                                        allow_hosts: tuple[str, ...] = (),
                                        *, fetcher: Any = None) -> dict:
    """RFC 8414 authorization-server metadata (plus OIDC discovery fallback)."""
    urls = _well_known_urls(
        issuer_url, "oauth-authorization-server", openid=True)
    return _fetch_metadata_urls(
        urls, tuple(allow_hosts or ()), fetcher,
        "OAuth authorization server metadata")


def discover_metadata(cfg: Any = None, server_url: Any = None,
                      oauth: dict | None = None, *,
                      allow_hosts: tuple[str, ...] | None = None,
                      fetcher: Any = None) -> dict:
    """Discover OAuth metadata and merge it into a copy of ``oauth``.

    Accepts flexible call shapes::

        discover_metadata(cfg, "https://mcp.example/mcp", oauth)
        discover_metadata("https://mcp.example/mcp", oauth=oauth)
        discover_metadata(cfg, oauth={..., "resource": "https://mcp/mcp"})

    Explicit ``oauth`` fields always win; discovered RFC 9728 / RFC 8414
    values fill only missing ``authorization_url`` (authorization_endpoint),
    ``token_url`` (token_endpoint), ``registration_endpoint`` and ``scopes``.
    """
    explicit = dict(oauth or {}) if isinstance(oauth, dict) else {}
    effective_cfg = cfg
    if isinstance(cfg, (str, bytes)):
        url_arg = cfg.decode() if isinstance(cfg, bytes) else cfg
        if isinstance(server_url, dict) and oauth is None:
            # discover_metadata(url, oauth_dict) convenience form.
            explicit = dict(server_url)
            server_url = url_arg
        elif server_url is None:
            server_url = url_arg
        effective_cfg = None
    elif isinstance(cfg, dict) and not explicit:
        if server_url is None:
            # A bare oauth dict as the first argument is a convenience alias.
            explicit = dict(cfg)
            effective_cfg = None
        elif isinstance(server_url, dict) and oauth is None:
            explicit = dict(cfg)
            server_url = str(server_url.get("resource")
                             or server_url.get("url")
                             or server_url.get("server_url") or "")
            effective_cfg = None
    elif isinstance(server_url, dict) and oauth is None:
        explicit = dict(server_url)
        server_url = ""
    if server_url is None or server_url == "":
        server_url = (explicit.get("resource") or explicit.get("url")
                      or explicit.get("server_url") or "")
    server_url = str(server_url or "").strip()
    if allow_hosts is None:
        allow_hosts = tuple(
            getattr(effective_cfg, "fetch_allowed_hosts", ()) or ())
    allow = tuple(allow_hosts or ())
    merged = dict(explicit)

    protected: dict = {}
    auth_meta: dict = {}
    issuer = str(explicit.get("authorization_server")
                 or explicit.get("issuer") or "").strip()

    if server_url:
        try:
            protected = fetch_protected_resource_metadata(
                server_url, allow, fetcher=fetcher)
        except OAuthError as exc:
            msg = str(exc)
            if "HTTP 404" not in msg and "not found" not in msg.lower():
                raise
        if isinstance(protected, dict):
            servers = protected.get("authorization_servers")
            if not issuer and isinstance(servers, list) and servers:
                issuer = str(servers[0] or "").strip()
            if protected.get("resource") and not merged.get("resource"):
                merged["resource"] = str(protected.get("resource"))
            if protected.get("authorization_servers")                     and not merged.get("authorization_servers"):
                merged["authorization_servers"] = list(
                    protected.get("authorization_servers") or [])
            scopes = protected.get("scopes_supported")
            if scopes and not merged.get("scopes"):
                merged["scopes"] = [str(s) for s in scopes if str(s).strip()]
    if not issuer and server_url:
        u = urllib.parse.urlparse(server_url)
        if u.scheme.lower() == "https" and u.netloc:
            issuer = f"{u.scheme.lower()}://{u.netloc}"
    if issuer:
        try:
            auth_meta = fetch_authorization_server_metadata(
                issuer, allow, fetcher=fetcher)
        except OAuthError as exc:
            msg = str(exc)
            if "HTTP 404" not in msg and "not found" not in msg.lower():
                raise
    if isinstance(auth_meta, dict):
        if auth_meta.get("issuer") and not merged.get("issuer"):
            merged["issuer"] = str(auth_meta.get("issuer"))
        mapping = (
            ("authorization_url", "authorization_endpoint"),
            ("token_url", "token_endpoint"),
            ("registration_endpoint", "registration_endpoint"),
        )
        for target, source in mapping:
            value = str(auth_meta.get(source) or "").strip()
            if value and not str(merged.get(target) or "").strip():
                merged[target] = value
        scopes = auth_meta.get("scopes_supported")
        if scopes and not merged.get("scopes"):
            merged["scopes"] = [str(s) for s in scopes if str(s).strip()]
    return merged


def ensure_oauth_metadata(cfg: Any, oauth: dict | None,
                          server_url: str = "", *,
                          fetcher: Any = None) -> dict:
    """Return oauth with metadata discovered when endpoints are missing."""
    merged = dict(oauth or {}) if isinstance(oauth, dict) else {}
    src = str(server_url or merged.get("resource") or merged.get("url")
              or merged.get("server_url") or merged.get("issuer")
              or merged.get("authorization_server") or "").strip()
    needs = not str(merged.get("token_url") or "").strip() \
        or not str(merged.get("authorization_url") or "").strip()
    if src and needs:
        merged = discover_metadata(
            cfg, src, merged, fetcher=fetcher)
    return merged


class OAuthError(RuntimeError):
    """An OAuth flow failed (unconfigured, refused, or unreachable).

    The message is always passed through `redact_credentials` so tokens can
    never leak through an exception, log or event string."""

    def __init__(self, message: Any = ""):
        self.raw_message = str(message if message is not None else "")
        self.message = redact_credentials(self.raw_message)
        super().__init__(self.message)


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
    oauth_eff = dict(oauth or {})
    token_url = str(oauth_eff.get("token_url") or "").strip()
    client_id = str(oauth_eff.get("client_id") or "").strip()
    if not token_url and (oauth_eff.get("resource") or oauth_eff.get("url")
                          or oauth_eff.get("server_url")
                          or oauth_eff.get("issuer")
                          or oauth_eff.get("authorization_server")):
        try:
            oauth_eff = ensure_oauth_metadata(cfg, oauth_eff)
            token_url = str(oauth_eff.get("token_url") or "").strip()
        except OAuthError:
            return None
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
    oauth_eff = dict(oauth or {}) if isinstance(oauth, dict) else {}
    needs_discovery = (not str(oauth_eff.get("authorization_url") or "").strip()
                       or not str(oauth_eff.get("token_url") or "").strip())
    if needs_discovery and (oauth_eff.get("resource") or oauth_eff.get("url")
                            or oauth_eff.get("server_url")
                            or oauth_eff.get("issuer")
                            or oauth_eff.get("authorization_server")):
        oauth_eff = ensure_oauth_metadata(cfg, oauth_eff)
    oauth = oauth_eff
    authorization_url = str(oauth.get("authorization_url") or "").strip()
    token_url = str(oauth.get("token_url") or "").strip()
    client_id = str(oauth.get("client_id") or "").strip()
    scopes = oauth.get("scopes") or ()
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
                  store: TokenStore | None = None,
                  server_url: str = "") -> OAuthToken | None:
    """Load (and, when expired, refresh) the token for a server's oauth spec."""
    oauth = dict(oauth or {})
    if server_url and (not oauth.get("token_url") or not oauth.get(
            "authorization_url")) and (oauth.get("resource")
                                       or oauth.get("url")
                                       or oauth.get("issuer")
                                       or oauth.get("authorization_server")):
        try:
            oauth = discover_metadata(cfg, server_url, oauth)
        except OAuthError:
            pass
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
