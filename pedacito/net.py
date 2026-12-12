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
import socket
import urllib.error
import urllib.request
from urllib.parse import urlparse

from . import security
from ._lazy import LazyModule

# `requests` is deferred to first use so importing this module never loads it.
requests = LazyModule("requests")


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

    def __init__(self, name, ip, host_header):
        super().__init__()
        self._pin_name = name
        self._pin_ip = ip
        self._pin_host = host_header

    def https_open(self, req):
        def factory(host, **kw):
            return _PinnedHTTPSConnection(
                host, pin_ip=self._pin_ip, pin_host=self._pin_host,
                pin_name=self._pin_name, context=self._context, **kw)
        return self.do_open(factory, req)


def urllib_opener(host: str, ip: str, host_header: str, *,
                  redirect: bool = False):
    """A stdlib opener pinned to `ip` with the original name kept in `Host`
    and TLS SNI. Direct connections only (ambient proxies are ignored, they
    would resolve the name again on their own); redirects are refused unless
    `redirect` is True."""
    handlers: list = [urllib.request.ProxyHandler({})]
    if not redirect:
        handlers.append(_NoAutoRedirect)
    handlers += [PinnedHTTPHandler(ip, host_header),
                 PinnedHTTPSHandler(host, ip, host_header)]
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
               headers=None, stream: bool = True):
    """One GET pinned to `ip` (the validated address for `host`). Direct
    connections only: `trust_env = False` ignores ambient proxy settings,
    because a proxy would resolve the name again on its own."""
    session = requests.Session()
    session.trust_env = False
    adapter = pinned_adapter_class()(host, ip)
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    try:
        return session.get(url, timeout=timeout, stream=stream,
                           allow_redirects=False,
                           headers={"User-Agent": "pedacito-fetch/1.0",
                                    **(headers or {})})
    finally:
        session.close()


def pinned_request(method: str, url: str, allowed_hosts=(), *,
                   json_body=None, headers=None, timeout: float = 30):
    """Resolve `url`'s host once via `security.resolve_checked` and run one
    pinned request with `trust_env=False` and `allow_redirects=False`. The
    caller must close the returned response."""
    host = (urlparse(url).hostname or "").strip().rstrip(".").lower()
    if not host:
        raise ValueError(f"URL has no hostname: {url!r}")
    named = tuple(a for a in (allowed_hosts or ())
                  if str(a).strip().lower().rstrip(".") == host)
    err, ips = security.resolve_checked(host, named)
    if err:
        raise ValueError(err)
    session = requests.Session()
    session.trust_env = False
    adapter = pinned_adapter_class()(host, ips[0])
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    try:
        kwargs = {"timeout": timeout, "allow_redirects": False,
                  "headers": {"User-Agent": "pedacito/1.0", **(headers or {})}}
        if json_body is not None:
            kwargs["json"] = json_body
        return session.request(method, url, **kwargs)
    finally:
        session.close()
