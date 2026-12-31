"""Shared IP-pinned SSRF-safe HTTP helpers (WP-9001b / ARCH-07).

Two transports, one guarantee: a URL's host is resolved ONCE by
`security.resolve_checked` (which judges every returned IP and refuses
loopback/link-local/private addresses unless the host is named explicitly),
and the connection is then pinned to the validated address at socket-connect
time. The original name is preserved in the `Host` header and in the TLS SNI /
certificate check, so a public name that resolves to a private IP (DNS
rebinding) is refused, and a second DNS answer cannot swap addresses
mid-request.

  * requests transport (lazy, no import until first use):
        `pinned_adapter_class()` / `PinnedHTTPAdapter`   -- the pinning adapter
        `pinned_get(url, host, ip)`                      -- one pinned GET
        `pinned_request(method, url, allowed_hosts=...)` -- resolve + pin in one
  * stdlib `urllib` transport (no third-party dependency):
        `pin_host_header(u)`                             -- Host header (name)
        `urllib_opener(host, ip, host_header)`           -- a pinned opener

`webfetch`, `mcp._HttpSession` and `mcp_oauth` share these so the SSRF guard
can never drift between sinks. Pure stdlib otherwise: `requests` is only
imported on first use via `_lazy.LazyModule`.
"""

from __future__ import annotations

import http.client
import os
import socket
import ssl
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

from . import security, surrogate_proxy
from ._lazy import LazyModule

# `requests` is deferred to first use so importing this module never loads it.
requests = LazyModule("requests")


class TransportConfigError(ValueError):
    """Invalid proxy / custom CA / TLS transport configuration (fail closed)."""


def validate_ca_bundle(ca_bundle_path) -> str:
    """Validate and expand a custom CA bundle path; never disables TLS.

    Raises :class:`TransportConfigError` when the path is missing, unreadable,
    not a regular file, or not a valid PEM certificate bundle.  An empty value
    returns ``""`` (use the system trust store).
    """
    raw = str(ca_bundle_path or "").strip()
    if not raw:
        return ""
    try:
        path = Path(raw).expanduser()
    except (OSError, ValueError) as exc:
        raise TransportConfigError(
            f"ca_bundle_path {raw!r} is not a valid path: {exc}") from exc
    if not path.exists():
        raise TransportConfigError(
            f"ca_bundle_path {str(path)!r} does not exist")
    if not path.is_file():
        raise TransportConfigError(
            f"ca_bundle_path {str(path)!r} is not a regular file")
    try:
        mode = path.stat().st_mode
    except OSError as exc:
        raise TransportConfigError(
            f"ca_bundle_path {str(path)!r} could not be inspected: {exc}") from exc
    if not os.access(path, os.R_OK) or (mode & 0o444) == 0:
        raise TransportConfigError(
            f"ca_bundle_path {str(path)!r} is not readable")
    try:
        with open(path, "rb") as fh:
            sample = fh.read(1)
    except OSError as exc:
        raise TransportConfigError(
            f"ca_bundle_path {str(path)!r} could not be read: {exc}") from exc
    if not sample:
        raise TransportConfigError(
            f"ca_bundle_path {str(path)!r} is empty; expected a PEM CA bundle")
    try:
        ssl.create_default_context(cafile=str(path))
    except (ssl.SSLError, OSError, ValueError) as exc:
        raise TransportConfigError(
            f"ca_bundle_path {str(path)!r} is not a valid PEM CA bundle: "
            f"{exc}") from exc
    return str(path)


def validate_proxy_url(proxy_url, *, label: str = "proxy") -> str:
    """Validate an HTTP(S)/SOCKS proxy URL; empty returns ``""``."""
    raw = str(proxy_url or "").strip()
    if not raw:
        return ""
    try:
        parsed = urlparse(raw)
    except ValueError as exc:
        raise TransportConfigError(f"{label} URL {raw!r} is invalid: {exc}") from exc
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https", "socks4", "socks4a", "socks5", "socks5h"):
        raise TransportConfigError(
            f"{label} URL {raw!r} must use http://, https:// or socks5://")
    if not parsed.hostname:
        raise TransportConfigError(f"{label} URL {raw!r} has no host")
    try:
        _ = parsed.port
    except ValueError as exc:
        raise TransportConfigError(f"{label} URL {raw!r} has an invalid port") from exc
    return raw


def _scheme_of(url_or_scheme: str) -> str:
    text = str(url_or_scheme or "").strip()
    if "://" in text:
        try:
            return (urlparse(text).scheme or "").lower()
        except ValueError:
            return ""
    low = text.lower()
    if low in ("http", "https"):
        return low
    return "https"


def _env_first(*names: str) -> str:
    for name in names:
        value = os.environ.get(name, "")
        if value:
            return value
    return ""


def _no_proxy_matches(url_or_host: str, no_proxy: str = "") -> bool:
    raw = str(no_proxy or "").strip()
    if not raw:
        return False
    text = str(url_or_host or "").strip()
    if "://" in text:
        try:
            parsed = urlparse(text)
            host = (parsed.hostname or "").lower().rstrip(".")
            port = parsed.port
        except ValueError:
            host, port = "", None
    else:
        host = text.lower().split("/", 1)[0].split(":", 1)[0].rstrip(".")
        port = None
    if not host:
        return False
    for entry in raw.split(","):
        item = entry.strip().lower()
        if not item:
            continue
        if item == "*":
            return True
        entry_host = item
        entry_port = None
        if ":" in item and not item.startswith("["):
            maybe_host, _, maybe_port = item.rpartition(":")
            if maybe_port.isdigit():
                entry_host, entry_port = maybe_host, int(maybe_port)
        entry_host = entry_host.lstrip(".")
        if entry_port is not None and port is not None                 and entry_port != port:
            continue
        if host == entry_host or host.endswith("." + entry_host):
            return True
    return False


def proxy_url_for(url_or_scheme: str = "https", cfg=None, *,
                  explicit: str | None = None, host: str = "") -> str:
    """Resolve the effective proxy URL for a scheme/URL.

    Precedence: explicit argument > configured ``https_proxy``/``http_proxy``/
    ``proxy`` > ambient ``HTTPS_PROXY``/``HTTP_PROXY``/``ALL_PROXY``.  NO_PROXY
    is honoured for full URLs/hosts.  Resolved per call (never cached).
    """
    scheme = _scheme_of(url_or_scheme)
    if explicit is not None:
        proxy = str(explicit or "")
    else:
        cfg_http = str(getattr(cfg, "http_proxy", "") or "") if cfg is not None else ""
        cfg_https = str(getattr(cfg, "https_proxy", "") or "") if cfg is not None else ""
        cfg_any = str(getattr(cfg, "proxy", "") or "") if cfg is not None else ""
        if scheme == "https":
            proxy = cfg_https or cfg_any or cfg_http
        else:
            proxy = cfg_http or cfg_any or cfg_https
        if not proxy:
            if scheme == "https":
                proxy = _env_first("HTTPS_PROXY", "https_proxy",
                                   "ALL_PROXY", "all_proxy")
                if not proxy:
                    proxy = _env_first("HTTP_PROXY", "http_proxy")
            else:
                proxy = _env_first("HTTP_PROXY", "http_proxy",
                                   "ALL_PROXY", "all_proxy")
                if not proxy:
                    proxy = _env_first("HTTPS_PROXY", "https_proxy")
    if not proxy:
        return ""
    proxy = validate_proxy_url(proxy)
    if not explicit:
        no_proxy = (str(getattr(cfg, "no_proxy", "") or "") if cfg is not None else "")             or _env_first("NO_PROXY", "no_proxy")
        if no_proxy and _no_proxy_matches(host or url_or_scheme, no_proxy):
            return ""
    return proxy


def ssl_context_for(cfg=None, ca_bundle_path=None) -> ssl.SSLContext:
    """Fail-closed TLS context honoring ``ca_bundle_path``.

    Certificate verification and hostname checking are always enabled; there
    is no code path that disables TLS verification.  An explicit
    ``verify_ssl = false`` on the config is refused rather than honoured.
    """
    if cfg is not None and getattr(cfg, "verify_ssl", True) is False:
        raise TransportConfigError(
            "TLS certificate verification cannot be disabled; remove "
            "verify_ssl = false and configure ca_bundle_path instead")
    raw = ca_bundle_path if ca_bundle_path is not None else (
        getattr(cfg, "ca_bundle_path", "") if cfg is not None else "")
    path = validate_ca_bundle(raw)
    try:
        ctx = ssl.create_default_context(cafile=path or None)
    except (ssl.SSLError, OSError) as exc:
        raise TransportConfigError(
            f"could not build TLS context from ca_bundle_path {path!r}: "
            f"{exc}") from exc
    ctx.check_hostname = True
    ctx.verify_mode = ssl.CERT_REQUIRED
    return ctx


def request_transport_options(cfg=None, *, url_or_scheme: str = "https",
                              ca_bundle_path=None, proxy=None,
                              host: str = "") -> dict:
    """Per-request TLS + proxy options (validated, never cached).

    Returns ``{"verify": <path or True>, "proxies": {...}, "ca_bundle_path",
    "proxy", "tls_verify": True}``.  Invalid ``ca_bundle_path`` raises
    :class:`TransportConfigError`; ``verify`` is never ``False``.
    """
    if cfg is not None and getattr(cfg, "verify_ssl", True) is False:
        raise TransportConfigError(
            "TLS certificate verification cannot be disabled; remove "
            "verify_ssl = false and configure ca_bundle_path instead")
    raw_ca = ca_bundle_path if ca_bundle_path is not None else (
        getattr(cfg, "ca_bundle_path", "") if cfg is not None else "")
    ca_path = validate_ca_bundle(raw_ca)
    scheme = _scheme_of(url_or_scheme)
    host_hint = host
    if not host_hint and "://" in str(url_or_scheme or ""):
        try:
            host_hint = str(url_or_scheme)
        except Exception:
            host_hint = ""
    if proxy is not None:
        single = validate_proxy_url(proxy)
        http_proxy = https_proxy = single
    else:
        http_proxy = proxy_url_for(
            "http", cfg, host=host_hint if scheme == "http" else "")
        https_proxy = proxy_url_for(
            "https", cfg, host=host_hint if scheme == "https" else "")
    proxies: dict[str, str] = {}
    if http_proxy:
        proxies["http"] = http_proxy
    if https_proxy:
        proxies["https"] = https_proxy
    return {
        "verify": ca_path or True,
        "proxies": proxies,
        "ca_bundle_path": ca_path,
        "proxy": https_proxy if scheme == "https" else http_proxy,
        "tls_verify": True,
    }


def configure_session_transport(session, cfg=None, *, url_or_scheme: str = "https",
                                ca_bundle_path=None, proxy=None, host: str = "") -> dict:
    """Apply fresh per-request TLS/proxy settings to a ``requests.Session``.

    Called before every outbound request so a config/env proxy or CA change
    takes effect immediately with no stale session cache.  Returns the options.
    """
    opts = request_transport_options(
        cfg, url_or_scheme=url_or_scheme, ca_bundle_path=ca_bundle_path,
        proxy=proxy, host=host)
    try:
        session.verify = opts["verify"]
    except Exception:
        pass
    try:
        session.proxies = dict(opts["proxies"])
    except Exception:
        pass
    return opts


def apply_transport_to_request_kwargs(cfg=None, *, url_or_scheme: str = "https",
                                      kw: dict | None = None,
                                      ca_bundle_path=None, proxy=None) -> dict:
    """Validate and attach fail-closed verify/proxies kwargs when configured."""
    opts = request_transport_options(
        cfg, url_or_scheme=url_or_scheme, ca_bundle_path=ca_bundle_path,
        proxy=proxy)
    out = dict(kw or {})
    if opts["verify"] is not True:
        out["verify"] = opts["verify"]
    if opts["proxies"]:
        out["proxies"] = dict(opts["proxies"])
    return out


# --------------------------------------------------------------------------- #
# stdlib urllib transport: connect to the validated IP, keep Host + SNI name
# --------------------------------------------------------------------------- #

class _NoAutoRedirect(urllib.request.HTTPRedirectHandler):
    """Surface 3xx responses as HTTPError instead of following them blind."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _pin_port(host: str):
    """Port of a request netloc (`name:port`, `[v6]:port`), else None."""
    if host.startswith("["):
        _, _, tail = host.partition("]")
        return int(tail[1:]) if tail.startswith(":") else None
    _, sep, port = host.rpartition(":")
    return int(port) if sep and port.isdigit() else None


def pin_host_header(u) -> str:
    """The Host header for a pinned request: the original name (with port),
    never the IP and never any userinfo the URL carried."""
    name = (u.hostname or "").lower()
    if ":" in name:                              # an IPv6 literal keeps []
        name = f"[{name}]"
    return f"{name}:{u.port}" if u.port else name


class _PinHostHeader:
    """Host keeps the original name while TCP goes to the pinned IP."""

    def putrequest(self, method, url, skip_host=False,
                   skip_accept_encoding=False):
        super().putrequest(method, url, skip_host=True,
                           skip_accept_encoding=skip_accept_encoding)
        self.putheader("Host", self._pin_host)


class _PinnedHTTPConnection(_PinHostHeader, http.client.HTTPConnection):
    """TCP to the SSRF-validated IP instead of re-resolving the name."""

    def __init__(self, host, *, pin_ip, pin_host, **kw):
        super().__init__(pin_ip, _pin_port(host), **kw)
        self._pin_host = pin_host


class _PinnedHTTPSConnection(_PinHostHeader, http.client.HTTPSConnection):
    """Same pin, plus TLS: SNI and the certificate check use the NAME even
    though the socket connects to the validated IP."""

    def __init__(self, host, *, pin_ip, pin_host, pin_name, context=None, **kw):
        super().__init__(pin_ip, _pin_port(host), context=context, **kw)
        self._pin_host = pin_host
        self._pin_name = pin_name

    def connect(self):
        # http.client's connect, with server_hostname pinned to the name.
        # Direct connections only (the opener carries ProxyHandler({})), so
        # there is no tunnel branch to mirror.
        sock = socket.create_connection((self.host, self.port),
                                        self.timeout, self.source_address)
        try:
            server_hostname = (self._pin_name
                               if self._context.check_hostname else None)
            self.sock = self._context.wrap_socket(
                sock, server_hostname=server_hostname)
        except BaseException:
            sock.close()
            raise


class PinnedHTTPHandler(urllib.request.HTTPHandler):
    """`http://` opener handler pinned to a validated IP."""

    def __init__(self, ip, host_header):
        super().__init__()
        self._pin_ip = ip
        self._pin_host = host_header

    def http_open(self, req):
        def factory(host, **kw):
            return _PinnedHTTPConnection(
                host, pin_ip=self._pin_ip, pin_host=self._pin_host, **kw)
        return self.do_open(factory, req)


class PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    """`https://` opener handler pinned to a validated IP (SNI keeps the name)."""

    def __init__(self, name, ip, host_header, context=None):
        super().__init__(context=context)
        self._pin_name = name
        self._pin_ip = ip
        self._pin_host = host_header

    def https_open(self, req):
        def factory(host, **kw):
            return _PinnedHTTPSConnection(
                host, pin_ip=self._pin_ip, pin_host=self._pin_host,
                pin_name=self._pin_name, context=self._context, **kw)
        return self.do_open(factory, req)


class SurrogateHeaderHandler(urllib.request.BaseHandler):
    """Resolve opaque surrogate credential handles at the outbound boundary.

    The real secret is injected only when the request host is explicitly
    approved for that handle; unapproved/unknown handles fail closed by
    raising :class:`surrogate_proxy.SurrogateDeniedError`.
    """

    handler_order = 100

    def _process(self, req):
        items = {str(k): str(v) for k, v in req.header_items()}
        if not items:
            return req
        resolved = surrogate_proxy.apply_headers(req.full_url, items)
        for key in list(req.headers):
            if key not in resolved:
                try:
                    req.remove_header(key)
                except Exception:
                    pass
        for key, value in resolved.items():
            if req.get_header(key) != value:
                req.add_unredirected_header(key, value)
                req.add_header(key, value)
        return req

    http_request = _process
    https_request = _process


def urllib_opener(host: str, ip: str, host_header: str, *,
                  redirect: bool = False, cfg=None, proxy=None,
                  ca_bundle_path=None):
    """A stdlib opener pinned to `ip` with the original name kept in `Host`
    and TLS SNI. Direct connections only by default (ambient proxies are
    ignored, they would resolve the name again on their own); an explicit
    configured proxy or custom CA bundle is honored fail-closed. Redirects are
    refused unless `redirect` is True. Surrogate credential handles in request
    headers are resolved host-side only for approved destination hosts."""
    opts = request_transport_options(
        cfg, url_or_scheme=f"https://{host_header}", proxy=proxy,
        ca_bundle_path=ca_bundle_path, host=host_header)
    ctx = ssl_context_for(cfg, opts["ca_bundle_path"] or None)
    proxy_url = opts.get("proxy") or ""
    if proxy_url:
        handlers: list = [
            urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url}),
            SurrogateHeaderHandler(),
        ]
        if not redirect:
            handlers.append(_NoAutoRedirect)
        handlers.append(urllib.request.HTTPSHandler(context=ctx))
        return urllib.request.build_opener(*handlers)
    handlers = [urllib.request.ProxyHandler({}),
                SurrogateHeaderHandler()]
    if not redirect:
        handlers.append(_NoAutoRedirect)
    handlers += [PinnedHTTPHandler(ip, host_header),
                 PinnedHTTPSHandler(host, ip, host_header, context=ctx)]
    return urllib.request.build_opener(*handlers)


# --------------------------------------------------------------------------- #
# requests transport: the SSRF-pinning adapter, built once on first use
# --------------------------------------------------------------------------- #

_PinnedAdapterClass = None


def pinned_adapter_class():
    """The SSRF-pinning `requests` adapter class, built once on first use so
    importing `net` never loads `requests`."""
    global _PinnedAdapterClass
    if _PinnedAdapterClass is not None:
        return _PinnedAdapterClass

    class _Adapter(requests.adapters.HTTPAdapter):
        """Connect to the SSRF-validated IP; Host, SNI and the certificate
        check keep the original name.

        The connection pool is keyed by the pinned IP, so urllib3's
        connect-time resolution can only ever use the address
        `security.resolve_checked` approved -- a second DNS answer (rebinding)
        never enters the request."""

        def __init__(self, name: str, ip: str):
            super().__init__()
            self._pin_name = name
            self._pin_ip = ip

        def send(self, request, **kwargs):
            u = urlparse(request.url)
            name = u.hostname or ""
            if ":" in name:                     # an IPv6 literal keeps []
                name = f"[{name}]"
            if u.port:
                name = f"{name}:{u.port}"
            # Surrogate credential handles become real headers ONLY here,
            # inside the host process, for an approved destination host.
            resolved = surrogate_proxy.apply_headers(
                request.url, dict(request.headers))
            for key in list(request.headers):
                if key not in resolved:
                    request.headers.pop(key, None)
            for key, value in resolved.items():
                request.headers[key] = value
            request.headers["Host"] = name
            return super().send(request, **kwargs)

        def get_connection_with_tls_context(self, request, verify, proxies=None,
                                            cert=None):
            host_params, pool_kwargs = \
                self.build_connection_pool_key_attributes(request, verify, cert)
            host_params["host"] = self._pin_ip
            if host_params.get("scheme") == "https":
                # TLS identity stays the NAME even though TCP goes to the IP.
                pool_kwargs["assert_hostname"] = self._pin_name
                pool_kwargs["server_hostname"] = self._pin_name
            return self.poolmanager.connection_from_host(
                **host_params, pool_kwargs=pool_kwargs)

    _PinnedAdapterClass = _Adapter
    return _PinnedAdapterClass


def __getattr__(name: str):
    """Resolve `PinnedHTTPAdapter` lazily (never import `requests` eagerly)."""
    if name == "PinnedHTTPAdapter":
        return pinned_adapter_class()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def pinned_get(url: str, host: str, ip: str, *, timeout: float = 15,
               headers=None, stream: bool = True, cfg=None,
               ca_bundle_path=None, proxy=None):
    """One GET pinned to `ip` (the validated address for `host`). Proxy and
    custom CA settings are resolved per request (fail closed) and `trust_env`
    is False so ambient environment settings cannot silently reroute a pinned
    connection; explicit configured proxy/CA options are passed through."""
    opts = request_transport_options(
        cfg, url_or_scheme=url, ca_bundle_path=ca_bundle_path, proxy=proxy)
    session = requests.Session()
    session.trust_env = False
    if not opts["proxies"]:
        adapter = pinned_adapter_class()(host, ip)
        session.mount("http://", adapter)
        session.mount("https://", adapter)
    request_headers = surrogate_proxy.apply_headers(
        url, {"User-Agent": "pedacito-fetch/1.0", **(headers or {})})
    try:
        return session.get(
            url, timeout=timeout, stream=stream, allow_redirects=False,
            headers=request_headers, verify=opts["verify"],
            proxies=dict(opts["proxies"]))
    finally:
        session.close()


def pinned_request(method: str, url: str, allowed_hosts=(), *,
                   json_body=None, data=None, headers=None,
                   timeout: float = 30, cfg=None, ca_bundle_path=None,
                   proxy=None):
    """Resolve `url`'s host once via `security.resolve_checked` and run one
    pinned request with `trust_env=False` and `allow_redirects=False`. The
    caller must close the returned response.

    `data` is an optional raw request body (bytes/str). Surrogate credential
    handles in `headers` are resolved host-side strictly for approved hosts;
    the SSRF pinning remains unchanged. An explicit configured proxy/CA bundle
    is honored fail-closed; ambient proxies are ignored for pinned requests.
    """
    host = (urlparse(url).hostname or "").strip().rstrip(".").lower()
    if not host:
        raise ValueError(f"URL has no hostname: {url!r}")
    opts = request_transport_options(
        cfg, url_or_scheme=url, ca_bundle_path=ca_bundle_path, proxy=proxy)
    named = tuple(a for a in (allowed_hosts or ())
                  if str(a).strip().lower().rstrip(".") == host)
    err, ips = security.resolve_checked(host, named)
    if err:
        raise ValueError(err)
    request_headers = surrogate_proxy.apply_headers(
        url, {"User-Agent": "pedacito/1.0", **(headers or {})})
    session = requests.Session()
    session.trust_env = False
    if not opts["proxies"]:
        adapter = pinned_adapter_class()(host, ips[0])
        session.mount("http://", adapter)
        session.mount("https://", adapter)
    try:
        kwargs = {"timeout": timeout, "allow_redirects": False,
                  "headers": request_headers, "verify": opts["verify"],
                  "proxies": dict(opts["proxies"])}
        if json_body is not None:
            kwargs["json"] = json_body
        if data is not None:
            kwargs["data"] = data
        return session.request(method, url, **kwargs)
    finally:
        session.close()
