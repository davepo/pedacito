"""Provider routing helpers and live requests lookup."""
import os
import sys
from urllib.parse import urlparse

class _LiveRequests:
    def __getattr__(self, name):
        package = sys.modules.get("pedacito.llm")
        module = getattr(package, "requests", None) if package is not None else None
        if module is None:
            import requests as package_requests
            return getattr(package_requests, name)
        return getattr(module, name)


requests = _LiveRequests()


_TRACKING_CLASSES = None
_WINDOWS_HTTP = sys.platform == "win32"


def _tracked_classes():
    """Build (lazily, once) a requests adapter + urllib3 pool subclasses that
    report every in-flight HTTPConnection to a tracker callback.

    Kept lazy so importing routing never imports requests/urllib3 eagerly,
    and built only when a real Session is created."""
    global _TRACKING_CLASSES
    if _TRACKING_CLASSES is not None:
        return _TRACKING_CLASSES
    import requests.adapters as _adapters
    from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool
    from urllib3.poolmanager import PoolManager, ProxyManager

    class _TrackedPoolMixin:
        _pedacito_tracker = None

        def _make_request(self, conn, *args, **kwargs):
            tracker = getattr(self, "_pedacito_tracker", None)
            if tracker is not None:
                try:
                    tracker(conn, True)
                except Exception:
                    pass
            try:
                return super()._make_request(conn, *args, **kwargs)
            finally:
                if tracker is not None:
                    try:
                        tracker(conn, False)
                    except Exception:
                        pass

    import select
    import socket
    import time

    class _InterruptibleSocket(socket.socket):
        """WinSock shutdown need not wake a timed select in another thread."""

        _read_stopped = False

        def shutdown(self, how):
            if how in (socket.SHUT_RD, socket.SHUT_RDWR):
                self._read_stopped = True
            return super().shutdown(how)

        def close(self):
            # HTTPConnection.close() can hand a still-readable response to
            # socket.makefile(). Respect that reader's ownership until the
            # underlying descriptor actually closes, unless shutdown ran.
            super().close()
            if self.fileno() < 0:
                self._read_stopped = True

        def recv_into(self, buffer, nbytes=0, flags=0):
            if self._read_stopped or self.fileno() < 0:
                raise ConnectionAbortedError("HTTP read stopped")
            timeout = self.gettimeout()
            if timeout == 0:
                return super().recv_into(buffer, nbytes, flags)
            deadline = None if timeout is None else time.monotonic() + timeout
            while not self._read_stopped:
                wait = 0.1
                if deadline is not None:
                    wait = min(wait, deadline - time.monotonic())
                    if wait <= 0:
                        raise TimeoutError("timed out")
                try:
                    ready = select.select([self], [], [], wait)[0]
                except (ValueError, OSError) as exc:
                    if self._read_stopped or self.fileno() < 0:
                        raise ConnectionAbortedError("HTTP read stopped") from exc
                    raise
                if self._read_stopped or self.fileno() < 0:
                    break
                if ready:
                    return super().recv_into(buffer, nbytes, flags)
            raise ConnectionAbortedError("HTTP read stopped")

    class _TrackedHTTPConnection(HTTPConnectionPool.ConnectionCls):
        def _new_conn(self):
            sock = super()._new_conn()
            if not _WINDOWS_HTTP or type(sock) is not socket.socket:
                return sock
            timeout = sock.gettimeout()
            fd = sock.detach()
            try:
                wrapped = _InterruptibleSocket(sock.family, sock.type, sock.proto, fileno=fd)
            except BaseException:
                socket.close(fd)
                raise
            try:
                wrapped.settimeout(timeout)
            except BaseException:
                wrapped.close()
                raise
            return wrapped

    class _TrackedHTTPPool(_TrackedPoolMixin, HTTPConnectionPool):
        ConnectionCls = _TrackedHTTPConnection

    class _TrackedHTTPSPool(_TrackedPoolMixin, HTTPSConnectionPool):
        pass

    class _TrackedPoolManager(PoolManager):
        def __init__(self, tracker, *args, **kwargs):
            self._pedacito_tracker = tracker
            super().__init__(*args, **kwargs)
            self.pool_classes_by_scheme = {
                "http": _TrackedHTTPPool, "https": _TrackedHTTPSPool}

        def _new_pool(self, scheme, host, port, request_context=None):
            pool = super()._new_pool(
                scheme, host, port, request_context=request_context)
            pool._pedacito_tracker = self._pedacito_tracker
            return pool

    class _TrackedProxyManager(ProxyManager):
        def __init__(self, tracker, *args, **kwargs):
            self._pedacito_tracker = tracker
            super().__init__(*args, **kwargs)
            self.pool_classes_by_scheme = {
                "http": _TrackedHTTPPool, "https": _TrackedHTTPSPool}

        def _new_pool(self, scheme, host, port, request_context=None):
            pool = super()._new_pool(
                scheme, host, port, request_context=request_context)
            pool._pedacito_tracker = self._pedacito_tracker
            return pool

    class _TrackingAdapter(_adapters.HTTPAdapter):
        def __init__(self, tracker, *args, **kwargs):
            self._pedacito_tracker = tracker
            super().__init__(*args, **kwargs)

        def init_poolmanager(self, connections, maxsize, block=False,
                             **pool_kwargs):
            self._pool_connections = connections
            self._pool_maxsize = maxsize
            self._pool_block = block
            self.poolmanager = _TrackedPoolManager(
                self._pedacito_tracker, num_pools=connections,
                maxsize=maxsize, block=block, **pool_kwargs)

        def proxy_manager_for(self, proxy, **proxy_kwargs):
            if proxy in self.proxy_manager:
                return self.proxy_manager[proxy]
            manager = None
            if proxy.lower().startswith("socks"):
                manager = super().proxy_manager_for(proxy, **proxy_kwargs)
            else:
                proxy_headers = self.proxy_headers(proxy)
                manager = _TrackedProxyManager(
                    self._pedacito_tracker, proxy,
                    num_pools=self._pool_connections,
                    maxsize=self._pool_maxsize, block=self._pool_block,
                    proxy_headers=proxy_headers, **proxy_kwargs)
            self.proxy_manager[proxy] = manager
            return manager

    _TRACKING_CLASSES = (_TrackingAdapter,)
    return _TRACKING_CLASSES


def track_session_cancellation(session, tracker) -> None:
    """Mount the in-flight connection tracker on a requests.Session.

    Best-effort: test doubles and non-standard sessions without ``mount`` are
    left untouched."""
    if session is None or tracker is None:
        return
    mount = getattr(session, "mount", None)
    if not callable(mount):
        return
    try:
        adapter_cls = _tracked_classes()[0]
        adapter = adapter_cls(tracker)
        mount("http://", adapter)
        mount("https://", adapter)
    except Exception:
        pass


def _native_transport(cfg) -> str | None:
    """Select the native provider adapter, preserving the dispatch precedence."""
    from .. import transport_anthropic, transport_gemini, transport_openai

    if transport_openai.is_openai_responses(cfg):
        return "openai_responses"
    if transport_anthropic.is_anthropic_native(cfg):
        return "anthropic"
    if transport_gemini.is_gemini_native(cfg):
        return "gemini"
    return None


def _is_remote(base_url: str) -> bool:
    try:
        host = (urlparse(base_url).hostname or "").lower()
    except ValueError:
        return False
    return host not in ("localhost", "127.0.0.1", "0.0.0.0", "::1", "")

def _server_root(base_url: str) -> str:
    """Strip a `/v1` or `/api/v1` suffix from base_url, leaving the server root
    where the native endpoints (`/api/v0/models`, `/api/show`, ...) live."""
    base = base_url.rstrip("/")
    for suffix in ("/api/v1", "/v1"):
        if base.endswith(suffix):
            return base[:-len(suffix)]
    return base

def _api_key(cfg) -> str:
    """The API key for a request: ``api_key_env`` (the name of an environment
    variable) beats ``api_key_keyring`` and ``api_key`` (including
    ``keyring:<service>/<account>``), so a secret never has to be written to
    the config file. Strata/Avalon/local-MoE profiles fall back to the
    conventional ``STRATA_API_KEY``/``AVALON_API_KEY`` variables when no
    explicit key is set (the built-in default is LM Studio's dummy
    "lm-studio"), matching ``servers._headers_for`` and
    ``settings_api._endpoint_auth``."""
    env = (getattr(cfg, "api_key_env", "") or "").strip()
    if env:
        value = os.environ.get(env, "")
        if not value and is_external_provider(cfg):
            # WP-9014 (CLI-06): never send an unauthenticated request for a
            # hosted profile and fail later with an opaque 401. Name the exact
            # missing variable and the two supported ways to provide it.
            from .errors import LLMError
            raise LLMError(
                f"Environment variable {env} is not set, but this hosted "
                f"profile uses api_key_env = \"{env}\".\n"
                f"  - Export it for this shell: export {env}=...\n"
                f"    (PowerShell: $env:{env}=\"...\")\n"
                "  - Or store it in the OS keyring: pdc config --keys\n"
                "  - Or point api_key_env at the variable that holds your key")
        return value
    kr_ref = getattr(cfg, "api_key_keyring", "") or ""
    raw_key = getattr(cfg, "api_key", "") or ""
    if kr_ref or (isinstance(raw_key, str)
                  and raw_key.strip().lower().startswith("keyring:")):
        from .. import secrets_store
        key = secrets_store.resolve_api_key(
            api_key=raw_key,
            api_key_env="",
            api_key_keyring=kr_ref,
        )
    else:
        key = raw_key
    provider = str(getattr(cfg, "provider", "") or "").lower()
    if not (_is_local_moe(cfg) or provider in (
            "strata", "avalon", "local-moe", "local_moe", "localmoe")):
        return key
    if key and key != "lm-studio":
        return key
    for name in ("STRATA_API_KEY", "AVALON_API_KEY"):
        key = os.environ.get(name, "") or key
    return key

def _is_explicitly_hosted(cfg) -> bool:
    """True when the config explicitly marks itself as hosted (``tier = "hosted"``
    or ``_hosted_server``), even when ``base_url`` is on loopback (e.g. a local
    forward proxy or loopback hosted test server)."""
    if cfg is None:
        return False
    tier = str(
        getattr(cfg, "active_tier", "") or getattr(cfg, "tier", "") or ""
    ).strip().lower()
    return tier == "hosted" or bool(getattr(cfg, "_hosted_server", False))


def _is_local_server(cfg) -> bool:
    """True for endpoints the user self-hosts, where the acceleration keys make
    sense: loopback, private-LAN/CGNAT/mDNS addresses, or a provider table
    entry that names a local runtime. Delegates to the one canonical predicate
    in config.py so the acceleration/sampling keys, hosted detection, tier
    heuristics and server discovery never disagree.

    An explicit ``tier = "hosted"`` (or ``_hosted_server = True``) always wins
    over loopback locality so hosted profiles never send local warmup probes,
    local unload/eviction calls, or local accelerator fields."""
    if _is_explicitly_hosted(cfg):
        return False
    from ..config import _endpoint_is_local
    return _endpoint_is_local(
        str(getattr(cfg, "base_url", "") or ""),
        str(getattr(cfg, "provider", "") or ""))

def is_external_provider(cfg) -> bool:
    """True when this config targets a hosted/cloud provider rather than
    loopback or the user's LAN. This is the one predicate the outbound
    secret guard, the GUI preflight and the TUI warning share."""
    try:
        return not _is_local_server(cfg)
    except Exception:
        return False

def _is_local_moe(cfg) -> bool:
    """True for a tiered local-MoE config (Strata/Avalon or a matching model
    on a self-hosted endpoint). Kept here as the single check the transport
    and the GUI/TUI read; the classification itself lives in config.py."""
    try:
        from ..config import is_local_moe
        return bool(is_local_moe(cfg))
    except Exception:
        return False


def cost_route(cfg, **kwargs):
    """The cache-first hosted routing decision (WP-8006).

    Kept here as the stable transport-facing seam so call sites never import
    ``pedacito.cost_router`` eagerly."""
    from .. import cost_router
    return cost_router.select_cost_route(cfg, **kwargs)


def cheap_subagent_model(cfg) -> str:
    """The provider's cheap helper model for fresh subagents/scouts."""
    from .. import cost_router
    return cost_router.cheap_subagent_model(cfg)


def cache_status_for(cfg, last_hit_at: float, **kwargs):
    """Live in-memory prompt-cache warm/cold status for a hosted endpoint."""
    from .. import cost_router
    return cost_router.cache_status_for(cfg, last_hit_at, **kwargs)


def specialty_advice(prompt: str, cfg, **kwargs):
    """Advisory semantic specialty + complexity recommendation (WP-8302).

    The import-light seam callers and WP-8303 use to consult the optional CPU
    semantic router without importing ``model2vec``/``numpy``. Returns
    ``((specialty, complexity), telemetry)``, or ``(None, telemetry)`` on
    fallback -- see :func:`pedacito.hybrid_routing.semantic_specialty_route`.
    """
    from .. import hybrid_routing
    return hybrid_routing.semantic_specialty_route(prompt, cfg, **kwargs)


def chat_advice(prompt: str, cfg, **kwargs):
    """Advisory semantic chat-type route recommendation (WP-8302).

    Returns ``(route, telemetry)`` or ``(None, telemetry)`` -- see
    :func:`pedacito.hybrid_routing.semantic_chat_route`.
    """
    from .. import hybrid_routing
    return hybrid_routing.semantic_chat_route(prompt, cfg, **kwargs)


__all__ = ['_api_key', '_is_local_moe', '_is_local_server', '_is_remote', '_native_transport', '_server_root', 'cache_status_for', 'cheap_subagent_model', 'cost_route', 'is_external_provider', 'requests', 'specialty_advice', 'chat_advice']
