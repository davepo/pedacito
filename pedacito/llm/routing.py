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
