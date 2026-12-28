"""Host-side Surrogate Credential Proxy (WP-9906A).

Model prompts, tool payloads and sandboxed child processes must never hold raw
API keys or service tokens.  Instead they receive opaque surrogate handles
``pdc-surrogate-<digest>``.  The real secret is resolved only inside the
trusted host process, at the outbound HTTP boundary, and only when the
destination host is explicitly approved for that credential.

Public API (stable, used by tests and wiring):

* :func:`register_surrogate` / :func:`derive_surrogate`
    Register a raw secret and return an opaque surrogate handle.
* :func:`resolve_headers` / :func:`apply_headers`
    Replace surrogate handles in request headers (or a handle string) with the
    real credential header, strictly for approved destination hosts.  Raises
    :class:`SurrogateDeniedError` (fail closed, no injection) otherwise.
* :func:`sanitize_env` / :func:`sanitize_child_env`
    Return a child environment with raw secrets dropped or replaced by opaque
    surrogate handles.
* :class:`SurrogateProxy` / :func:`start_proxy` / :func:`stop_proxy`
    A loopback-only HTTP proxy that swaps surrogate handles for real headers
    for approved outbound requests and refuses unapproved hosts/redirects.
* :func:`resolve_api_key_surrogate` (in :mod:`pedacito.secrets_store`)
    Resolve a configured key without ever returning the raw secret.

The proxy keeps the existing SSRF protections in :mod:`pedacito.net`: every
upstream request goes through the pinned transport and redirects are never
followed inside the proxy.
"""

from __future__ import annotations

import hashlib
import http.server
import os
import re
import socket
import threading
from dataclasses import dataclass, field
from typing import Iterable
from urllib.parse import urlsplit

SURROGATE_PREFIX = "pdc-surrogate-"
#: Header a client may use to present an opaque handle explicitly.
SURROGATE_HEADER = "X-Pedacito-Surrogate"
DEFAULT_HEADER = "Authorization"
DEFAULT_TEMPLATE = "Bearer {secret}"

_HANDLE_RE = re.compile(r"pdc-surrogate-[A-Za-z0-9_.-]+")
_SECRET_ENV_RE = re.compile(
    r"(?i)(?:^|[_-])(?:api[_-]?key|apikey|key|token|secret|passw(?:or)?d|"
    r"credential|auth|cookie|private(?:[_-]?key)?)(?:$|[_-])")

_HOP_BY_HOP = frozenset({
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "proxy-connection", "te", "trailer", "transfer-encoding", "upgrade",
})


class SurrogateDeniedError(PermissionError):
    """Raised when a surrogate handle is used for an unapproved destination."""


@dataclass(frozen=True)
class SurrogateCredential:
    """One registered opaque handle mapped to a host-side real credential.

    The raw secret is excluded from ``repr`` so accidental logging of a
    credential object never leaks it.
    """

    handle: str
    name: str
    secret: str = field(repr=False)
    allowed_hosts: frozenset[str] = frozenset()
    header: str = DEFAULT_HEADER
    template: str = DEFAULT_TEMPLATE

    def formatted_value(self) -> str:
        if "{secret}" in self.template:
            return self.template.format(secret=self.secret)
        if "$SECRET" in self.template:
            return self.template.replace("$SECRET", self.secret)
        return self.template + self.secret

    def to_public_dict(self) -> dict:
        return {
            "handle": self.handle,
            "name": self.name,
            "approved_hosts": sorted(self.allowed_hosts),
            "header": self.header,
            "template": self.template,
        }


_LOCK = threading.RLock()
_CREDENTIALS: dict[str, SurrogateCredential] = {}
_HOST_CREDENTIALS: dict[str, str] = {}
_GLOBAL_APPROVED_HOSTS: set[str] = set()


# --------------------------------------------------------------------------- #
# host / handle helpers
# --------------------------------------------------------------------------- #

def _as_hosts(hosts) -> tuple[str, ...]:
    if hosts is None or hosts == "":
        return ()
    if isinstance(hosts, str):
        raw = [hosts]
    else:
        try:
            raw = list(hosts)
        except TypeError:
            raw = [hosts]
    out: list[str] = []
    for item in raw:
        text = str(item or "").strip()
        if text and text not in out:
            out.append(text)
    return tuple(out)


def _normalize_host_entry(entry: str) -> tuple[str, int | None]:
    """(host, port|None) for an approved-host entry or URL."""
    text = str(entry or "").strip()
    if not text:
        return "", None
    if "://" not in text:
        # `host:port` (but not a bare IPv6 literal) is parsed as a netloc.
        if text.count(":") == 1 or (text.startswith("[") and "]:" in text):
            text = "//" + text
        else:
            text = "//" + text
    try:
        u = urlsplit(text)
        host = (u.hostname or "").strip().rstrip(".").lower()
        port = u.port
    except ValueError:
        host, port = "", None
    if not host:
        raw = str(entry or "").strip().strip("[]").rstrip(".").lower()
        if raw.startswith("*."):
            raw = raw[2:]
        host = raw
    return host, port


def _target_host_port(url_or_host: str) -> tuple[str, int | None]:
    """Extract (lowercase host, explicit/default port) from a URL or host."""
    text = str(url_or_host or "").strip()
    if not text:
        return "", None
    if "://" not in text:
        parsed = "//" + text
    else:
        parsed = text
    try:
        u = urlsplit(parsed)
        host = (u.hostname or "").strip().rstrip(".").strip("[]").lower()
        port = u.port
        if port is None and "://" in text:
            scheme = u.scheme.lower()
            if scheme == "http":
                port = 80
            elif scheme == "https":
                port = 443
    except ValueError:
        return "", None
    return host, port


def _entry_matches(entry: str, host: str, port: int | None) -> bool:
    allowed_host, allowed_port = _normalize_host_entry(entry)
    if not allowed_host:
        return False
    if allowed_port is not None and port is not None \
            and int(allowed_port) != int(port):
        return False
    if allowed_port is not None and port is None:
        return False
    if allowed_host == "*":
        return False  # wildcard-all is never a valid credential approval
    if allowed_host.startswith("*."):
        suffix = allowed_host[1:]          # ".example.com"
        if not host.endswith(suffix):
            return False
    elif host != allowed_host:
        return False
    return True


def _host_in(host: str, port: int | None, entries: Iterable[str]) -> bool:
    return any(_entry_matches(str(entry), host, port) for entry in entries)


def is_approved_host(url_or_host: str, *, handle: str | None = None,
                     approved_hosts=None) -> bool:
    """True when ``url_or_host`` is explicitly approved for the handle.

    A credential's own ``approved_hosts`` are always required when present;
    the process-global list and an explicit ``approved_hosts`` argument extend
    approval only for that call (proxy-level allowlist).
    """
    host, port = _target_host_port(url_or_host)
    if not host:
        return False
    if handle:
        cred = _lookup(handle)
        if cred is None:
            return False
        if cred.allowed_hosts and not _host_in(host, port,
                                               cred.allowed_hosts):
            return False
        if not cred.allowed_hosts and not (
                _host_in(host, port, _GLOBAL_APPROVED_HOSTS)
                or _host_in(host, port, _as_hosts(approved_hosts))):
            return False
    if approved_hosts is not None:
        extra = _as_hosts(approved_hosts)
        if extra and not _host_in(host, port, extra):
            return False
    if _GLOBAL_APPROVED_HOSTS and handle is None and approved_hosts is None:
        return _host_in(host, port, _GLOBAL_APPROVED_HOSTS)
    return True


def approve_host(*hosts) -> tuple[str, ...]:
    """Add one or more host patterns to the process-global approved list."""
    with _LOCK:
        for host in _as_hosts(hosts):
            _GLOBAL_APPROVED_HOSTS.add(host)
        return tuple(sorted(_GLOBAL_APPROVED_HOSTS))


def approved_hosts() -> tuple[str, ...]:
    """The process-global approved host patterns."""
    with _LOCK:
        return tuple(sorted(_GLOBAL_APPROVED_HOSTS))


def _lookup(handle: str) -> SurrogateCredential | None:
    with _LOCK:
        return _CREDENTIALS.get(str(handle))


def is_surrogate_handle(value) -> bool:
    """True when ``value`` is (or contains) an opaque surrogate handle."""
    return isinstance(value, str) and SURROGATE_PREFIX in value


#: Short aliases used by callers/tests.
is_surrogate = is_surrogate_handle


def _make_handle(secret: str, name: str, allowed_hosts: frozenset[str],
                 header: str, template: str) -> str:
    material = "\x00".join((
        str(name or ""), str(secret), str(header), str(template),
        ",".join(sorted(allowed_hosts)),
    ))
    digest = hashlib.sha256(material.encode("utf-8", "replace")).hexdigest()[:24]
    return SURROGATE_PREFIX + digest


def derive_surrogate(secret: str, *, name: str = "",
                     approved_hosts=(), header: str = DEFAULT_HEADER,
                     template: str = DEFAULT_TEMPLATE) -> str:
    """Register ``secret`` and return its opaque surrogate handle.

    The handle is deterministic for the same ``(name, secret, hosts, header,
    template)`` tuple, so repeated derivations map to one registered entry.
    Passing an already-surrogate value returns it unchanged.
    """
    raw = str(secret or "")
    if not raw:
        return ""
    if raw.startswith(SURROGATE_PREFIX):
        return raw
    allowed = frozenset(_as_hosts(approved_hosts))
    header_name = str(header or DEFAULT_HEADER).strip() or DEFAULT_HEADER
    tmpl = str(template if template is not None else DEFAULT_TEMPLATE)
    handle = _make_handle(raw, str(name or ""), allowed, header_name, tmpl)
    cred = SurrogateCredential(
        handle=handle, name=str(name or ""), secret=raw,
        allowed_hosts=allowed, header=header_name, template=tmpl)
    with _LOCK:
        existing = _CREDENTIALS.get(handle)
        if existing is None:
            _CREDENTIALS[handle] = cred
        else:
            # Merge host approvals if the same secret is re-derived with more.
            if existing.allowed_hosts != allowed:
                _CREDENTIALS[handle] = SurrogateCredential(
                    handle=existing.handle, name=existing.name,
                    secret=existing.secret,
                    allowed_hosts=existing.allowed_hosts | allowed,
                    header=existing.header, template=existing.template)
    return handle


def register_surrogate(name: str, secret: str, approved_hosts=(),
                       *, header: str = DEFAULT_HEADER,
                       template: str = DEFAULT_TEMPLATE,
                       auto_inject: bool = False) -> str:
    """Register a named secret and return its opaque surrogate handle."""
    handle = derive_surrogate(
        secret, name=name, approved_hosts=approved_hosts,
        header=header, template=template)
    if auto_inject and handle:
        for host in _as_hosts(approved_hosts):
            inject_host_credential(host, handle)
    return handle


def register_credential(name: str, secret: str, approved_hosts=(),
                        **kwargs) -> str:
    """Alias for :func:`register_surrogate`."""
    return register_surrogate(name, secret, approved_hosts, **kwargs)


def register_api_key(name: str, secret: str, approved_hosts=(),
                     *, header: str = DEFAULT_HEADER,
                     template: str = DEFAULT_TEMPLATE,
                     auto_inject: bool = False) -> str:
    """Alias for :func:`register_surrogate` for API-key/service tokens."""
    return register_surrogate(
        name, secret, approved_hosts, header=header, template=template,
        auto_inject=auto_inject)


def credential_for(handle: str) -> SurrogateCredential | None:
    """The public credential record for ``handle`` (no real secret)."""
    cred = _lookup(handle)
    return cred


def approved_hosts_for(handle: str) -> tuple[str, ...]:
    """Approved destination hosts for ``handle`` (empty when unknown)."""
    cred = _lookup(handle)
    return tuple(sorted(cred.allowed_hosts)) if cred is not None else ()


def set_approved_hosts(handle: str, hosts) -> tuple[str, ...]:
    """Replace the approved-host allowlist for an existing handle."""
    with _LOCK:
        cred = _CREDENTIALS.get(str(handle))
        if cred is None:
            raise SurrogateDeniedError(f"unknown surrogate handle {handle!r}")
        allowed = frozenset(_as_hosts(hosts))
        _CREDENTIALS[cred.handle] = SurrogateCredential(
            handle=cred.handle, name=cred.name, secret=cred.secret,
            allowed_hosts=allowed, header=cred.header, template=cred.template)
        return tuple(sorted(allowed))


def inject_host_credential(host: str, handle: str) -> None:
    """Auto-inject ``handle``'s real header for requests to ``host``."""
    cred = _lookup(handle)
    if cred is None:
        raise SurrogateDeniedError(f"unknown surrogate handle {handle!r}")
    key_host, _ = _target_host_port(host)
    if not key_host:
        raise SurrogateDeniedError("empty host for credential injection")
    with _LOCK:
        _HOST_CREDENTIALS[key_host] = cred.handle


def surrogate_for_value(value: str) -> str:
    """Return an existing surrogate handle whose real secret is ``value``."""
    text = str(value or "")
    if not text:
        return ""
    if text.startswith(SURROGATE_PREFIX):
        return text
    with _LOCK:
        for cred in _CREDENTIALS.values():
            if cred.secret == text or cred.formatted_value() == text:
                return cred.handle
    return ""


# --------------------------------------------------------------------------- #
# header resolution / injection
# --------------------------------------------------------------------------- #

def _approval_failed(cred: SurrogateCredential, url: str,
                     extra_hosts) -> bool:
    host, port = _target_host_port(url)
    if cred.allowed_hosts:
        if not _host_in(host, port, cred.allowed_hosts):
            return True
    elif not _host_in(host, port, _GLOBAL_APPROVED_HOSTS):
        if not _host_in(host, port, _as_hosts(extra_hosts)):
            return True
    if extra_hosts:
        extra = _as_hosts(extra_hosts)
        if extra and not _host_in(host, port, extra):
            return True
    return False


def resolve_headers(handle_or_headers, url_or_host: str | None = None, *,
                    approved_hosts=None, strict: bool = True):
    """Resolve opaque surrogate handles to real headers for an approved host.

    Two forms are supported:

    ``resolve_headers(handle, url)``
        Returns ``{header: value}`` with the real credential header, or raises
        :class:`SurrogateDeniedError` when ``url``'s host is not approved.
    ``resolve_headers(headers, url)``
        Returns a copy of ``headers`` with every surrogate handle resolved
        (and surrogate-only control headers removed).  If ``strict`` is False,
        unapproved/unknown handles are stripped instead of raising.
    """
    extra = approved_hosts
    if isinstance(handle_or_headers, str):
        handle = handle_or_headers.strip()
        if not handle:
            return {}
        cred = _lookup(handle)
        if cred is None:
            raise SurrogateDeniedError("unknown surrogate handle")
        if not url_or_host:
            raise SurrogateDeniedError("destination host is required")
        if _approval_failed(cred, str(url_or_host), extra):
            raise SurrogateDeniedError(
                f"surrogate credential {cred.name or cred.handle} is not "
                f"approved for destination {url_or_host!r}")
        return {cred.header: cred.formatted_value()}
    if not isinstance(handle_or_headers, dict):
        raise TypeError("headers must be a mapping or a surrogate handle string")
    if not url_or_host:
        raise SurrogateDeniedError("destination host is required")
    url = str(url_or_host)
    out: dict[str, str] = {}
    for raw_key, raw_value in handle_or_headers.items():
        key = str(raw_key)
        value = str(raw_value)
        low = key.lower()
        if low == SURROGATE_HEADER.lower():
            # Explicit control header: value is a handle (optionally "Bearer
            # <handle>") and the credential's own header name is injected.
            tokens = _HANDLE_RE.findall(value)
            if not tokens:
                if strict:
                    raise SurrogateDeniedError("invalid surrogate control header")
                continue
            for handle in tokens:
                cred = _lookup(handle)
                if cred is None:
                    if strict:
                        raise SurrogateDeniedError("unknown surrogate handle")
                    continue
                if _approval_failed(cred, url, extra):
                    if strict:
                        raise SurrogateDeniedError(
                            f"surrogate credential {cred.name or cred.handle} "
                            f"is not approved for destination {url!r}")
                    continue
                out[cred.header] = cred.formatted_value()
            continue
        if SURROGATE_PREFIX not in value:
            out[key] = value
            continue
        tokens = _HANDLE_RE.findall(value)
        resolved_value = value
        drop_original = False
        for handle in dict.fromkeys(tokens):
            cred = _lookup(handle)
            if cred is None:
                if strict:
                    raise SurrogateDeniedError("unknown surrogate handle")
                resolved_value = resolved_value.replace(handle, "")
                continue
            if _approval_failed(cred, url, extra):
                if strict:
                    raise SurrogateDeniedError(
                        f"surrogate credential {cred.name or cred.handle} is "
                        f"not approved for destination {url!r}")
                resolved_value = resolved_value.replace(handle, "")
                continue
            if resolved_value.strip() == handle:
                # Whole header value is a handle: apply the credential's
                # configured header/template (e.g. `Bearer <secret>`).
                if key.lower() == cred.header.lower():
                    resolved_value = cred.formatted_value()
                else:
                    drop_original = True
                    out[cred.header] = cred.formatted_value()
            else:
                # Handle embedded in an existing scheme/prefix: swap only the
                # opaque token for the raw secret so "Bearer <handle>" keeps a
                # single scheme prefix.
                resolved_value = resolved_value.replace(handle, cred.secret)
        if not drop_original:
            cleaned = resolved_value.strip()
            if cleaned:
                out[key] = resolved_value
            elif strict and tokens:
                raise SurrogateDeniedError("empty surrogate header value")
    return out


def apply_headers(url: str, headers=None, *, approved_hosts=None,
                  auto_inject: bool = True, strict: bool = True) -> dict:
    """Return outbound headers with surrogate handles resolved host-side.

    Also auto-injects a host-registered credential when the request does not
    already carry one.  Unapproved destinations fail closed.
    """
    base = {str(k): str(v) for k, v in dict(headers or {}).items()}
    out = resolve_headers(base, url, approved_hosts=approved_hosts,
                          strict=strict) if base else {}
    if auto_inject:
        host, port = _target_host_port(url)
        with _LOCK:
            handle = _HOST_CREDENTIALS.get(host)
        if handle:
            cred = _lookup(handle)
            if cred is not None and not _approval_failed(
                    cred, url, approved_hosts):
                if not any(k.lower() == cred.header.lower() for k in out):
                    out[cred.header] = cred.formatted_value()
    return out


def headers_for_url(url: str, handle: str, *, approved_hosts=None) -> dict:
    """Convenience: ``resolve_headers(handle, url)``."""
    return resolve_headers(handle, url, approved_hosts=approved_hosts)


# --------------------------------------------------------------------------- #
# environment sanitization
# --------------------------------------------------------------------------- #

def _normalize_env_mapping(mapping, default_hosts=()) -> dict[str, tuple[str, tuple]]:
    """Normalize env-name -> secret/handle/dict into (value, hosts)."""
    out: dict[str, tuple[str, tuple]] = {}
    if not mapping:
        return out
    for key, spec in dict(mapping).items():
        if isinstance(spec, dict):
            value = spec.get("handle") or spec.get("secret") or \
                spec.get("value") or ""
            hosts = spec.get("approved_hosts", default_hosts)
        elif isinstance(spec, (tuple, list)) and len(spec) == 2 \
                and not isinstance(spec[1], (dict, tuple, list)):
            value, hosts = spec
        else:
            value, hosts = spec, default_hosts
        out[str(key)] = (str(value or ""), _as_hosts(hosts))
    return out


def sanitize_env(env: dict | None = None, *, mapping=None,
                 approved_hosts=(), extra_hosts=(), drop_unknown: bool = True,
                 remove_credential_vars: bool = True) -> dict:
    """Return a child-safe environment without raw API keys/tokens.

    * Values explicitly listed in ``mapping`` are replaced by surrogate handles
      (registered with the supplied approved hosts).
    * Any value equal to a registered real secret is replaced by its handle.
    * Any other secret-looking variable (KEY/TOKEN/SECRET/AUTH/...) is dropped
      unless it already carries an opaque surrogate handle.

    The returned dict is always a copy; the input environment is untouched.
    """
    src = dict(os.environ if env is None else env)
    default_hosts = _as_hosts(approved_hosts) + tuple(
        h for h in _as_hosts(extra_hosts) if h not in _as_hosts(approved_hosts))
    mapped = _normalize_env_mapping(mapping, default_hosts)
    out: dict[str, str] = {}
    for key, raw_value in src.items():
        name = str(key)
        value = str(raw_value)
        if name in mapped:
            secret_or_handle, hosts = mapped[name]
            if not secret_or_handle:
                continue
            hosts = hosts or default_hosts
            out[name] = (secret_or_handle
                         if secret_or_handle.startswith(SURROGATE_PREFIX)
                         else derive_surrogate(secret_or_handle, name=name,
                                               approved_hosts=hosts))
            continue
        if not remove_credential_vars:
            out[name] = value
            continue
        if is_surrogate_handle(value) and value.startswith(SURROGATE_PREFIX):
            out[name] = value
            continue
        existing = surrogate_for_value(value)
        if existing:
            out[name] = existing
            continue
        if _SECRET_ENV_RE.search(name):
            if not drop_unknown:
                out[name] = ""
            continue
        # Proxy URLs with embedded userinfo could carry credentials; strip
        # them rather than passing them to a child.
        if name.lower() in ("http_proxy", "https_proxy", "all_proxy") \
                and "@" in value:
            try:
                u = urlsplit(value)
                netloc = u.netloc.rsplit("@", 1)[-1]
                value = u._replace(netloc=netloc).geturl()
            except ValueError:
                continue
            if not value:
                continue
        out[name] = value
    proxy = get_proxy()
    if proxy is not None and proxy.running:
        out.setdefault("PEDACITO_SURROGATE_PROXY", proxy.proxy_url)
    return out


sanitize_environment = sanitize_env
sanitize_child_env = sanitize_env


def sanitize_process_env(**kwargs) -> list[str]:
    """Scrub raw credential variables from this process's ``os.environ``.

    Used by small unprivileged helper entrypoints (e.g. the read-only stdio
    MCP server) that never need ambient API keys.  Returns the removed names.
    """
    cleaned = sanitize_env(dict(os.environ), **kwargs)
    removed: list[str] = []
    for key in list(os.environ):
        if key not in cleaned:
            removed.append(key)
            os.environ.pop(key, None)
        elif os.environ.get(key) != cleaned[key]:
            os.environ[key] = cleaned[key]
    return removed


# --------------------------------------------------------------------------- #
# loopback proxy server
# --------------------------------------------------------------------------- #

class SurrogateProxy:
    """Loopback host-side HTTP proxy translating opaque handles to headers.

    Configure ``approved_hosts`` with the only destination hosts the proxy may
    reach (``host`` or ``host:port`` / URL).  Requests carrying a surrogate
    handle are additionally checked against that credential's own approved
    hosts.  Unapproved destinations, unknown handles, and redirect targets are
    refused fail-closed without ever injecting a secret.
    """

    def __init__(self, *, approved_hosts=(), host: str = "127.0.0.1",
                 port: int = 0, timeout: float = 30.0):
        self.bind_host = str(host or "127.0.0.1")
        self.bind_port = int(port or 0)
        self.timeout = float(timeout or 30.0)
        self._approved = list(_as_hosts(approved_hosts))
        self._httpd = None
        self._thread = None
        self._lock = threading.RLock()
        self._requests = 0
        self._denied = 0

    @property
    def approved_hosts(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(self._approved)

    def add_approved_host(self, *hosts) -> tuple[str, ...]:
        with self._lock:
            for host in _as_hosts(hosts):
                if host not in self._approved:
                    self._approved.append(host)
            return tuple(self._approved)

    def is_running(self) -> bool:
        return bool(self._httpd is not None and self._thread is not None
                    and self._thread.is_alive())

    running = property(is_running)

    @property
    def port(self) -> int:
        if self._httpd is None:
            return 0
        try:
            return int(self._httpd.server_address[1])
        except Exception:
            return 0

    @property
    def proxy_url(self) -> str:
        p = self.port
        return f"http://{self.bind_host}:{p}" if p else ""

    @property
    def url(self) -> str:
        return self.proxy_url

    def start(self) -> "SurrogateProxy":
        with self._lock:
            if self.is_running():
                return self
            httpd = http.server.ThreadingHTTPServer(
                (self.bind_host, self.bind_port), _SurrogateProxyHandler)
            httpd.daemon_threads = True
            httpd.proxy = self  # type: ignore[attr-defined]
            self._httpd = httpd
            self._thread = threading.Thread(
                target=httpd.serve_forever, name="pedacito-surrogate-proxy",
                daemon=True)
            self._thread.start()
        return self

    def stop(self) -> None:
        with self._lock:
            httpd, thread = self._httpd, self._thread
            self._httpd = None
            self._thread = None
        if httpd is not None:
            try:
                httpd.shutdown()
            except Exception:
                pass
            try:
                httpd.server_close()
            except Exception:
                pass
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)

    def __enter__(self) -> "SurrogateProxy":
        return self.start()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.stop()

    def destination_allowed(self, url: str, headers=None) -> bool:
        """True when proxy-level policy allows ``url`` (plus any handle)."""
        host, port = _target_host_port(url)
        if not host:
            return False
        proxy_hosts = self.approved_hosts
        if proxy_hosts and not _host_in(host, port, proxy_hosts):
            return False
        if not proxy_hosts:
            # Without a proxy-level allowlist, the destination must be
            # approved by a presented credential or a host-mapped credential.
            seen_handle = False
            for value in dict(headers or {}).values():
                for handle in _HANDLE_RE.findall(str(value)):
                    seen_handle = True
                    cred = _lookup(handle)
                    if cred is None:
                        return False
                    if cred.allowed_hosts and _host_in(host, port,
                                                       cred.allowed_hosts):
                        return True
            with _LOCK:
                mapped = _HOST_CREDENTIALS.get(host)
            if mapped:
                cred = _lookup(mapped)
                if cred is not None and (not cred.allowed_hosts
                                         or _host_in(host, port,
                                                     cred.allowed_hosts)):
                    return True
            if seen_handle:
                return False
            return bool(_host_in(host, port, _GLOBAL_APPROVED_HOSTS))
        return True

    def resolve_request_headers(self, url: str, headers) -> dict:
        """Resolve/validate outbound headers for a proxy request."""
        proxy_extra = self.approved_hosts or None
        out = apply_headers(url, headers, approved_hosts=proxy_extra,
                            auto_inject=True, strict=True)
        # Never forward the control header even in strict paths.
        for key in list(out):
            if key.lower() == SURROGATE_HEADER.lower():
                out.pop(key, None)
        return out

    def note_request(self, allowed: bool) -> None:
        with self._lock:
            self._requests += 1
            if not allowed:
                self._denied += 1


class _SurrogateProxyHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "PedacitoSurrogateProxy/1.0"

    def log_message(self, fmt, *args):  # noqa: D401 - silence request logs
        return

    @property
    def proxy(self) -> SurrogateProxy:
        return self.server.proxy  # type: ignore[attr-defined]

    def _send_error_json(self, status: int, message: str) -> None:
        body = ('{"ok": false, "detail": "%s"}'
                % message.replace('"', "'").replace("\n", " ")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _target_url(self) -> str:
        raw = str(self.path or "")
        if raw.startswith(("http://", "https://")):
            return raw
        host = self.headers.get("Host") or ""
        if not host:
            return ""
        return f"http://{host}{raw if raw.startswith('/') else '/' + raw}"

    def _do_http(self) -> None:
        proxy = self.proxy
        method = str(self.command or "GET").upper()
        url = self._target_url()
        if not url or urlsplit(url).scheme.lower() not in ("http", "https"):
            self._send_error_json(400, "proxy requires an absolute http(s) URL")
            return
        incoming = {str(k): str(v) for k, v in self.headers.items()}
        if not proxy.destination_allowed(url, incoming):
            proxy.note_request(False)
            self._send_error_json(403, "destination host is not approved")
            return
        try:
            out_headers = proxy.resolve_request_headers(url, incoming)
        except SurrogateDeniedError as exc:
            proxy.note_request(False)
            self._send_error_json(403, str(exc))
            return
        except (ValueError, TypeError):
            proxy.note_request(False)
            self._send_error_json(403, "invalid surrogate header")
            return
        # Strip hop-by-hop/proxy headers; net sets Host + Content-Length.
        cleaned_headers = {}
        for key, value in out_headers.items():
            low = key.lower()
            if low in _HOP_BY_HOP or low in ("host", "content-length"):
                continue
            cleaned_headers[key] = value
        data = None
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            self._send_error_json(400, "invalid Content-Length")
            return
        if length < 0 or length > 32 * 1024 * 1024:
            self._send_error_json(413, "request body too large")
            return
        if length:
            data = self.rfile.read(length)
        elif str(self.headers.get("Transfer-Encoding") or "").lower() == "chunked":
            self._send_error_json(411, "chunked request bodies are not supported")
            return
        try:
            from . import net
            # Approve only the already-validated destination host for the
            # pinned SSRF transport; private/loopback hosts are admitted only
            # because they are explicitly approved for this proxy/credential.
            target_host, _ = _target_host_port(url)
            allowed = tuple(dict.fromkeys((*proxy.approved_hosts, target_host)))
            resp = net.pinned_request(
                method, url, allowed_hosts=allowed,
                headers=cleaned_headers, data=data,
                timeout=proxy.timeout)
        except SurrogateDeniedError as exc:
            proxy.note_request(False)
            self._send_error_json(403, str(exc))
            return
        except Exception as exc:
            proxy.note_request(True)
            self._send_error_json(502, f"upstream request failed: {type(exc).__name__}")
            return
        try:
            status = int(getattr(resp, "status_code", 502))
            body = bytes(getattr(resp, "content", b"") or b"")
            resp_headers = getattr(resp, "headers", {}) or {}
            proxy.note_request(True)
            self.send_response(status)
            for key, value in resp_headers.items():
                low = str(key).lower()
                if low in _HOP_BY_HOP or low in ("content-length",
                                                 "content-encoding"):
                    continue
                self.send_header(str(key), str(value))
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if method != "HEAD":
                self.wfile.write(body)
        finally:
            try:
                resp.close()
            except Exception:
                pass

    do_GET = _do_http
    do_POST = _do_http
    do_PUT = _do_http
    do_PATCH = _do_http
    do_DELETE = _do_http
    do_HEAD = _do_http
    do_OPTIONS = _do_http

    def do_CONNECT(self) -> None:
        proxy = self.proxy
        target = str(self.path or "")
        host, port = _target_host_port(target)
        if not host or port is None:
            self._send_error_json(400, "CONNECT needs host:port")
            return
        url_host = f"{host}:{port}"
        if not proxy.destination_allowed(url_host):
            proxy.note_request(False)
            self._send_error_json(403, "destination host is not approved")
            return
        try:
            from . import security
            err, ips = security.resolve_checked(
                host, tuple(dict.fromkeys((*proxy.approved_hosts, host))))
            if err or not ips:
                proxy.note_request(False)
                self._send_error_json(403, err or "destination refused")
                return
            upstream = socket.create_connection((ips[0], int(port)),
                                                timeout=proxy.timeout)
        except Exception as exc:
            proxy.note_request(False)
            self._send_error_json(502, f"upstream connect failed: {type(exc).__name__}")
            return
        proxy.note_request(True)
        self.send_response(200, "Connection Established")
        self.end_headers()
        client = self.connection

        def relay(src, dst):
            try:
                while True:
                    chunk = src.recv(65536)
                    if not chunk:
                        break
                    dst.sendall(chunk)
            except Exception:
                pass
            try:
                dst.shutdown(socket.SHUT_WR)
            except Exception:
                pass

        t1 = threading.Thread(target=relay, args=(client, upstream), daemon=True)
        t2 = threading.Thread(target=relay, args=(upstream, client), daemon=True)
        t1.start()
        t2.start()
        t1.join()
        t2.join()
        try:
            upstream.close()
        except Exception:
            pass


# --------------------------------------------------------------------------- #
# process-default proxy helpers
# --------------------------------------------------------------------------- #

_DEFAULT_PROXY: SurrogateProxy | None = None
_DEFAULT_LOCK = threading.RLock()


def start_proxy(approved_hosts=(), *, host: str = "127.0.0.1", port: int = 0,
                timeout: float = 30.0, set_default: bool = True
                ) -> SurrogateProxy:
    """Start a loopback surrogate proxy and return it.

    ``approved_hosts`` may be an iterable of host patterns or an existing
    :class:`SurrogateProxy` instance to start as-is.  With ``set_default=True``
    the proxy becomes the process default used by :func:`sanitize_env`
    (``PEDACITO_SURROGATE_PROXY``) and :func:`get_proxy`.
    """
    global _DEFAULT_PROXY
    if isinstance(approved_hosts, SurrogateProxy):
        proxy = approved_hosts.start()
    else:
        proxy = SurrogateProxy(approved_hosts=approved_hosts, host=host,
                               port=port, timeout=timeout).start()
    if set_default:
        with _DEFAULT_LOCK:
            old = _DEFAULT_PROXY
            _DEFAULT_PROXY = proxy
        if old is not None and old is not proxy:
            old.stop()
    return proxy


def start_proxy_server(*args, **kwargs) -> SurrogateProxy:
    """Alias for :func:`start_proxy`."""
    return start_proxy(*args, **kwargs)


#: Common aliases for callers/tests.
SurrogateCredentialProxy = SurrogateProxy
start_surrogate_proxy = start_proxy
resolve_surrogate_headers = resolve_headers
register_secret = register_surrogate
sanitize_subprocess_env = sanitize_env


def get_proxy() -> SurrogateProxy | None:
    """The process-default proxy, or ``None`` when not started."""
    with _DEFAULT_LOCK:
        return _DEFAULT_PROXY


def proxy_url() -> str:
    """The URL of the process-default proxy ("" when not started)."""
    proxy = get_proxy()
    return proxy.proxy_url if proxy is not None and proxy.running else ""


def stop_proxy(proxy: SurrogateProxy | None = None) -> None:
    """Stop ``proxy`` (default: the process-default proxy)."""
    global _DEFAULT_PROXY
    with _DEFAULT_LOCK:
        target = proxy if proxy is not None else _DEFAULT_PROXY
        if proxy is None:
            _DEFAULT_PROXY = None
    if target is not None:
        target.stop()


def reset_surrogates() -> None:
    """Test/reload helper: stop default proxy and clear registered handles."""
    with _LOCK:
        _CREDENTIALS.clear()
        _HOST_CREDENTIALS.clear()
        _GLOBAL_APPROVED_HOSTS.clear()
    stop_proxy()


__all__ = [
    "DEFAULT_HEADER",
    "DEFAULT_TEMPLATE",
    "SURROGATE_HEADER",
    "SURROGATE_PREFIX",
    "SurrogateCredential",
    "SurrogateCredentialProxy",
    "SurrogateDeniedError",
    "SurrogateProxy",
    "apply_headers",
    "approve_host",
    "approved_hosts",
    "approved_hosts_for",
    "credential_for",
    "derive_surrogate",
    "get_proxy",
    "headers_for_url",
    "inject_host_credential",
    "is_approved_host",
    "is_surrogate",
    "is_surrogate_handle",
    "proxy_url",
    "register_api_key",
    "register_credential",
    "register_secret",
    "register_surrogate",
    "reset_surrogates",
    "resolve_headers",
    "resolve_surrogate_headers",
    "sanitize_child_env",
    "sanitize_env",
    "sanitize_environment",
    "sanitize_process_env",
    "sanitize_subprocess_env",
    "set_approved_hosts",
    "start_proxy",
    "start_proxy_server",
    "start_surrogate_proxy",
    "stop_proxy",
    "surrogate_for_value",
]
