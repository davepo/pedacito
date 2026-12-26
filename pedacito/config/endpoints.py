"""Endpoint detection and execution-class classification for Pedacito.

Split out of the single-module `pedacito.config` in WP-5001A. Every name is
re-exported from `pedacito.config`, so existing imports keep working.
"""

from __future__ import annotations

import ipaddress
import re
from urllib.parse import urlparse

from .. import kvcache as kv_cache_mod
from .schema import Config, ConfigError


def _live_config():
    """The `pedacito.config` package, resolved lazily for monkeypatch parity."""
    import pedacito.config as _cfg_pkg
    return _cfg_pkg


def kv_quant_bits(value: str) -> float | None:
    """Effective bits per cache element for a quantization name, or None if unset."""
    try:
        return kv_cache_mod.kv_quant_bits(value)
    except ValueError as exc:
        raise ConfigError(str(exc)) from exc


# Docker/Podman publish their host machine under these aliases from inside a
# container. A model server reached this way runs on the SAME box as the agent,
# so it must stay local (local-only protections and local tuning apply) rather
# than being classified as a hosted API.
_LOCAL_HOSTS = ("localhost", "127.0.0.1", "0.0.0.0", "::1", "",
                "host.docker.internal", "host.containers.internal")


def _hostname(base_url: str) -> str:
    """Lower-cased host of `base_url`, or "" when it cannot be parsed."""
    try:
        return (urlparse(base_url).hostname or "").lower()
    except ValueError:
        return ""


_PRICE_FIELDS = ("price_input_per_mtok", "price_output_per_mtok",
                 "price_cached_per_mtok", "price_cache_write_per_mtok",
                 "price_reasoning_per_mtok")


def fill_default_prices(cfg: Config) -> None:
    """Fill the price_* fields from the provider price table for known hosted
    endpoints (approximate USD list prices per million tokens). Only touched
    when every price field is still at its built-in default and the endpoint
    is remote; any explicit price wins, and local servers stay at 0."""
    if any(cfg.sources.get(k, "default") != "default" for k in _PRICE_FIELDS):
        return
    if _endpoint_is_local(cfg.base_url, getattr(cfg, "provider", "")):
        return
    try:
        from .. import providers as providers_mod
        if hasattr(providers_mod, "default_prices_with_meta"):
            prices, source, meta = providers_mod.default_prices_with_meta(
                cfg.base_url, cfg.model)
        else:
            prices = providers_mod.default_prices(cfg.base_url, cfg.model)
            source = "builtin" if prices else ""
            meta = {}
    except Exception:
        return
    # WP-9806A: a host-only Tier-3 fallback is an unverified estimate, not a
    # model price. Never stamp it onto the config as if it were known/exact.
    if source == "unverified_host_estimate" or (
            isinstance(meta, dict) and meta.get("unverified_host_estimate")):
        return
    if not prices:
        return
    host = _hostname(cfg.base_url)
    for key, value in prices.items():
        if key == "price_reasoning_per_mtok" and not hasattr(
                cfg, "price_reasoning_per_mtok"):
            continue
        setattr(cfg, key, float(value))
        cfg.sources[key] = (
            f"provider price table ({host or cfg.model}); "
            "set price_* explicitly to override")


def cost_blind_warning(cfg: Config) -> str:
    """A max_cost budget with no prices can never trigger: every call
    estimates $0. Name it instead of silently ignoring the budget. (Kept out
    of budget_warnings, which early-returns for hosted APIs -- exactly where
    cost budgets matter.)"""
    if float(getattr(cfg, "max_cost", 0) or 0) <= 0:
        return ""
    if (float(getattr(cfg, "price_input_per_mtok", 0) or 0)
            or float(getattr(cfg, "price_output_per_mtok", 0) or 0)):
        return ""
    return ("max_cost is set but price_input_per_mtok and "
            "price_output_per_mtok are both 0: spend estimates stay $0 and "
            "the budget can never trigger. Set the price_* fields (USD per "
            "million tokens) for this model, or drop --max-cost.")


def is_hosted(cfg: Config) -> bool:
    """True when the config targets a remote API rather than a local server.

    Signals: `tier = "hosted"` / `active_tier = "hosted"`, a detected hosted
    server, or a non-local base_url. `json_mode = "object"` is NOT a hosted
    signal (WP-8106): local loopback/LAN servers may legitimately need
    JSON-object mode, and treating it as hosted skipped every local budget fit.
    auto_fit and llm.py leave hosted budgets unclamped because there is no
    hardware window to fit them to.
    """
    tier = str(
        getattr(cfg, "active_tier", "") or getattr(cfg, "tier", "") or ""
    ).strip().lower()
    if tier == "hosted" or bool(getattr(cfg, "_hosted_server", False)):
        return True
    # R7V2-NEW-01: a profile-scoped explicit `tier = "hosted"` is a declared
    # billing class even when its base_url is loopback/LAN (a local forward
    # proxy or a hosted mock). Derived role/specialist/helper configs clear
    # active_tier before re-deriving hosted-ness (roles._refresh_hosted_flags),
    # so honor the active profile's own explicit tier here or a hosted helper
    # silently degrades to local $0 billing.
    try:
        profile = str(getattr(cfg, "active_profile", "") or "").strip()
        profiles = getattr(cfg, "profiles", None)
        body = profiles.get(profile) if isinstance(profiles, dict) and profile else None
        if isinstance(body, dict):
            own_tier = str(
                body.get("tier", "") or body.get("active_tier", "") or ""
            ).strip().lower()
            if own_tier == "hosted":
                return True
    except Exception:
        pass
    return not _endpoint_is_local(cfg.base_url, getattr(cfg, "provider", ""))


def _guess_tier(name: str, body: dict) -> str | None:
    """Infer which PRESETS tier a profile is for, from its model/base_url.

    This maps to the LEGACY preset keys only (``tiny``/``small``/``medium``/
    ``large``/``local-moe``/``hosted``), which downstream callers (``pack_for``,
    ``scorecard_tier``) still read. Open-ended size-agnostic band decisions
    (``<=14b`` / ``15b-39b`` / ``40b+`` / ``hosted``) are made by
    ``pedacito/tiers.py::resolve_model_band``, so the legacy preset keys and
    their pinned boundary test stay intact.
    """
    hay = " ".join([name.lower(),
                    str(body.get("model", "")).lower(),
                    str(body.get("base_url", "")).lower()])
    # A hosted tier only applies to a REMOTE endpoint. Matching the model or
    # profile name alone mislabels local GGUFs (e.g. a DeepSeek-Coder build
    # served from 127.0.0.1) as hosted, which then drops them from every
    # local-only pool. An explicit local base_url decides; with no base_url
    # the name heuristic still stands (the config's fallback may be remote).
    base = str(body.get("base_url", "") or "")
    remote = not base or not _endpoint_is_local(
        base, str(body.get("provider", "") or ""))
    if is_local_moe(model=body.get("model"), provider=body.get("provider"),
                    profile=name, base_url=base):
        return "local-moe"
    if remote and any(h in hay for h in ("deepseek", "openai", "anthropic",
                                         "api.", "moonshot", "x.ai", "groq",
                                         "together", "mistral.ai", "hosted")):
        return "hosted"
    m = re.search(r"(?<![\d.])(\d{1,3})\s*b(?![\d.])", hay)
    if m:
        size = int(m.group(1))
        if size <= 4:
            return "tiny"
        if size <= 10:
            return "small"
        if size <= 20:
            return "medium"
        return "large"
    # WP-8106: no ``*B`` parameter token in the id (e.g. Inkling-2-Mini) --
    # infer the tier from the model file size (server metadata, a scan record
    # or a calibrated card) instead of returning None and letting the profile
    # fall into the bare universal budgets.
    size_bytes = 0
    for key in ("model_size_bytes", "size_bytes"):
        try:
            size_bytes = int(body.get(key) or 0)
        except (TypeError, ValueError):
            size_bytes = 0
        if size_bytes > 0:
            break
    if size_bytes > 0:
        from .. import tiers
        quant = str(body.get("model_quant") or body.get("quant") or "")
        tier = tiers.tier_from_size_bytes(size_bytes, quant)
        if tier:
            return tier
    return None


# Real self-host ranges: RFC 1918 plus RFC 6598 carrier-grade NAT (a homelab
# behind a CGNAT gateway -- or a Tailscale 100.x address -- is still the user's
# box), and IPv6 unique-local addresses. Deliberately NOT `addr.is_private`:
# Python 3.11.4+ reports `is_private == False` for 100.64.0.0/10, yet still
# flags the IANA documentation carve-outs (192.0.2.0/24, 198.51.100.0/24,
# 203.0.113.0/24) that route nowhere a user self-hosts.
_LAN_V4_NETS = tuple(ipaddress.ip_network(n) for n in
                     ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
                      "100.64.0.0/10"))


_LAN_V6_NETS = (ipaddress.ip_network("fc00::/7"),)


# Runtime/provider labels that name a self-hosted server, whatever the URL says
# (a tunneled box still runs on the user's hardware). Matched case-insensitively
# as exact spellings (after normalising separators), so "my-ollama-proxy" does
# not become local merely because it resembles a runtime name.
_LOCAL_PROVIDER_LABELS = ("local", "llamacpp", "llama.cpp", "lemonade",
                          "lemond", "vllm", "lmstudio", "ollama",
                          "strata", "avalon")


_LOCAL_PROVIDER_COMPACT = frozenset(
    re.sub(r"[\s_.-]+", "", label.lower())
    for label in _LOCAL_PROVIDER_LABELS + ("local-moe", "mlx-lm", "sglang",
                                           "tabbyapi", "koboldcpp", "localai"))


# Known public hosted API hosts. These are the provider's own cloud endpoints
# and MUST never be classified as local even when a stale local provider label
# (e.g. "lemonade" inherited from the active config) is passed alongside: a
# profile whose base_url points at api.deepseek.com is always a remote API,
# whatever the runtime label says. A genuine private tunnel -- a LAN IP or a
# custom host the user points at their own box -- still stays local through an
# EXPLICIT local runtime label, because its host is not in this set.
_HOSTED_API_HOSTS = frozenset((
    "api.deepseek.com", "api.openai.com", "api.anthropic.com",
    "generativelanguage.googleapis.com", "openrouter.ai", "api.groq.com",
    "api.moonshot.cn", "api.z.ai", "api.x.ai", "api.mistral.ai",
    "api.together.xyz", "api.together.ai",
))

# Hosts matched by domain suffix so subdomain spellings (dashscope vs
# dashscope-intl on Alibaba Cloud, or any provider-owned API subdomain) all
# count as hosted. A host that is not in either set still falls through to the
# IP/loopback/label checks below.
_HOSTED_API_SUFFIXES = tuple((
    ".aliyuncs.com", ".deepseek.com", ".openai.com", ".anthropic.com",
    ".googleapis.com", ".openrouter.ai", ".groq.com", ".moonshot.cn",
    ".z.ai", ".x.ai", ".mistral.ai", ".together.xyz", ".together.ai",
))


def _is_known_hosted_host(host: str) -> bool:
    """True when `host` is a known public hosted API endpoint."""
    host = (host or "").lower().rstrip(".")
    if not host:
        return False
    if host in _HOSTED_API_HOSTS:
        return True
    return any(host.endswith(suffix) for suffix in _HOSTED_API_SUFFIXES)


def _endpoint_is_local(base_url: str, provider: str = "") -> bool:
    """True for a loopback/private-LAN/CGNAT/mDNS endpoint (the places a user
    self-hosts a model server), or for an explicit local provider label. The
    ONE canonical predicate every call site delegates to, so the tier
    heuristic, the acceleration/sampling keys, and hosted detection all agree.

    IPv4 recognises loopback, link-local, RFC 1918 (10/8, 172.16/12,
    192.168/16) and RFC 6598 CGNAT/Tailscale (100.64.0.0/10). It does NOT rely
    on `addr.is_private`, which in Python 3.11.4+ drops 100.64.0.0/10
    (`is_private == False`) yet still flags the IANA documentation carve-outs.
    IPv6 recognises loopback, link-local and ULA (fc00::/7).
    """
    host = _hostname(base_url)
    if host in _LOCAL_HOSTS or host.endswith(".local"):
        return True
    # A known public hosted API host is NEVER local, even when a stale local
    # provider label (inherited from the active config) is passed alongside:
    # only the ENDPOINT decides for these cloud hosts. A genuine tunnel on a
    # private/custom host is not in this set, so an explicit local label there
    # still falls through to the check below and stays local.
    if _is_known_hosted_host(host):
        return False
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        addr = None
    if addr is not None:
        if addr.is_loopback or addr.is_link_local:
            return True
        nets = _LAN_V4_NETS if addr.version == 4 else _LAN_V6_NETS
        if any(addr in net for net in nets):
            return True
    name = str(provider or "").strip().lower()
    if not name:
        return False
    try:
        from .. import providers as providers_mod
        if providers_mod.is_local_runtime_label(name):
            return True
    except Exception:
        pass
    # Exact legacy spellings only: a label that merely contains a runtime name
    # ("my-ollama-proxy") must not make an arbitrary remote endpoint local.
    compact = re.sub(r"[\s_.-]+", "", name)
    return compact in _LOCAL_PROVIDER_COMPACT


# --- model capability profiles ------------------------------------------------
# Three execution classes, each with its own transport and budget rules:
#
#   local-dense  a conventional local model (<35B): one GPU queue, modest
#                output budgets, a short timeout.
#   local-moe    a tiered MoE server (Strata, Avalon, or a model whose id says
#                so): frontier reasoning on local hardware. It gets a generous
#                output budget (reasoning must not be cut mid-thought), native
#                sampling, reasoning_effort when configured, exactly one
#                concurrent stream, and a long timeout for weight loading and
#                a slow 30k-token prefill.
#   hosted       a remote API: the provider's own sampling, budgets and
#                reasoning controls.
EXECUTION_PROFILES = ("local-dense", "local-moe", "hosted")


LOCAL_MOE_PROVIDERS = ("strata", "avalon", "local-moe", "local_moe",
                       "localmoe", "tiered-moe")


LOCAL_MOE_TIMEOUT = 600.0


LOCAL_MOE_MAX_TOKENS = 8192


LOCAL_MOE_MAX_TOKENS_COMPLEX = 16384


# Model-id patterns for MoE servers whose runtime label is not configured.
# Spelled loosely so separators and vendor prefixes do not matter:
# qwen3.8-flash, Qwen3_8_Flash, deepseek-v4.1-flash, qwen3-35b-a3b, *moe*.
_LOCAL_MOE_PATTERNS = (
    re.compile(r"qwen[\s._-]*3[\s._-]*8[\s._-]*flash", re.IGNORECASE),
    re.compile(r"deepseek[\s._-]*v?[\s._-]*4(?:[\s._-]*1)?[\s._-]*flash",
               re.IGNORECASE),
    re.compile(r"qwen[\s._-]*(?:3[\s._-]*)?35[\s._-]*b[\s._-]*a[\s._-]*3"
               r"[\s._-]*b", re.IGNORECASE),
    # General Qwen3/Qwen4 tiered-MoE id: `<total>b-a<active>b`, e.g.
    # qwen3-30b-a3b, qwen4-35b-a3b, Qwen4-35B-A3B-GGUF-UD-IQ4_NL.
    re.compile(r"qwen[\s._-]*(?:3|4)(?:\.\d+)?[\s._-]*\d+[\s._-]*b"
               r"[\s._-]*a[\s._-]*\d+[\s._-]*b", re.IGNORECASE),
    re.compile(r"(?:^|[\s/_.-])moe(?:$|[\s/_.-])", re.IGNORECASE),
)


def _cfg_get(cfg, key: str, default=""):
    """Read one value from a Config, a profile body, or a SimpleNamespace."""
    if cfg is None:
        return default
    if isinstance(cfg, dict):
        return cfg.get(key, default)
    return getattr(cfg, key, default)


def _local_moe_texts(cfg=None, model=None, provider=None, base_url=None,
                     profile=None) -> tuple[str, str, str, str]:
    """The four haystacks the classifier uses, from keyword args first, then
    from the config object (a Config, a profile body, or a namespace)."""
    if cfg is not None:
        model = model if model is not None else _cfg_get(cfg, "model", "")
        provider = (provider if provider is not None
                    else _cfg_get(cfg, "provider", "")
                    or _cfg_get(cfg, "server_type", ""))
        base_url = (base_url if base_url is not None
                    else _cfg_get(cfg, "base_url", ""))
        profile = (profile if profile is not None
                   else _cfg_get(cfg, "active_profile", "")
                   or _cfg_get(cfg, "profile", ""))
        # A hand-built Config may carry only [profiles.NAME] values; read the
        # active profile's body when the top-level fields are still defaults.
        profiles = _cfg_get(cfg, "profiles", {}) or {}
        body = profiles.get(profile) if isinstance(profiles, dict) else None
        if isinstance(body, dict):
            model = model or body.get("model", "")
            provider = provider or body.get("provider", "") \
                or body.get("server_type", "")
            base_url = base_url or body.get("base_url", "")
    elif isinstance(model, str) and model.lower().startswith(("http://",
                                                             "https://")):
        # is_local_moe("http://127.0.0.1:8000/v1") from a one-string call.
        base_url, model = model, ""
    return (str(model or ""), str(provider or ""), str(base_url or ""),
            str(profile or ""))


def is_local_moe(cfg=None, model=None, provider=None, base_url=None,
                 profile=None) -> bool:
    """True when this model/provider belongs to the `local-moe` class.

    Auto-detection, either signal is enough:
      * the runtime/provider label (or profile name) is strata, avalon or
        local-moe; or
      * a LOCAL endpoint's model id matches a tiered-MoE pattern
        (qwen3.8-flash, deepseek-v4.1-flash, qwen35b-a3b, *moe*).

    A remote endpoint is only local-moe when its provider explicitly says so;
    otherwise it stays hosted even if the model id looks like a MoE."""
    model_s, provider_s, base_s, profile_s = _local_moe_texts(
        cfg, model, provider, base_url, profile)
    label = " ".join((provider_s, profile_s)).strip().lower()
    label = re.sub(r"[\s_]+", "-", label)
    if any(word in label for word in LOCAL_MOE_PROVIDERS):
        return True
    local = True
    if base_s:
        local = _endpoint_is_local(base_s, provider_s)
    if not local:
        return False
    return any(p.search(model_s) for p in _LOCAL_MOE_PATTERNS)


# Sparse-MoE model-id markers beyond the tiered local-moe server patterns:
# the A3B/A4B/A2B "active params" spellings (qwen3-30b-a3b), Mixtral's
# `mixtral`/`8x7b`, and the generic `moe` token. Used by the execution-direct
# prompting helper (`is_sparse_moe`) so a sparse expert model gets strictly
# direct, execution-focused prompts instead of verbose planning boilerplate.
_SPARSE_MOE_PATTERNS = (
    re.compile(r"a\d+b", re.IGNORECASE),           # a3b, a4b, a2b
    re.compile(r"\bmixtral\b", re.IGNORECASE),
    re.compile(r"\d+x\d+b", re.IGNORECASE),        # 8x7b, 8x22b
    re.compile(r"(?:^|[\s/_.-])moe(?:$|[\s/_.-])", re.IGNORECASE),
)


def is_sparse_moe(cfg=None, model=None, provider=None, base_url=None,
                  profile=None) -> bool:
    """True for a sparse Mixture-of-Experts model: a tiered local-moe server
    (`is_local_moe`), or a model id that names sparse experts (a3b/a4b/a2b,
    mixtral, NxMb, moe). Sparse-MoE profiles keep prompts strictly direct and
    execution-focused and skip `plan_threshold` pre-splits unless a task is
    truly multi-module."""
    if is_local_moe(cfg, model, provider, base_url, profile):
        return True
    model_s, _provider_s, _base_s, _profile_s = _local_moe_texts(
        cfg, model, provider, base_url, profile)
    return any(p.search(model_s) for p in _SPARSE_MOE_PATTERNS)


def capability_profile(cfg=None, model=None, provider=None, base_url=None,
                       profile=None) -> str:
    """Classify a model/provider as "local-moe", "local-dense" or "hosted".

    Hosted-ness is decided by the endpoint (the same rule as `is_hosted`),
    except an explicit strata/avalon/local-moe provider, which is always a
    local-MoE runtime."""
    if is_local_moe(cfg, model, provider, base_url, profile):
        return "local-moe"
    from types import SimpleNamespace
    probe = cfg if cfg is not None else SimpleNamespace(
        model=model or "", provider=provider or "", base_url=base_url or "",
        active_profile=profile or "", active_tier="", _hosted_server=False,
        json_mode="schema")
    try:
        return "hosted" if _live_config().is_hosted(probe) else "local-dense"
    except Exception:
        return "local-moe" if is_local_moe(probe) else "local-dense"


# Readable aliases: callers name the same idea a capability profile, an
# execution profile, or a model class.
model_profile = capability_profile


execution_profile = capability_profile


classify_model = capability_profile


detect_local_moe = is_local_moe


local_moe = is_local_moe


def local_moe_output_budget(complex_plan: bool = False) -> int:
    """The default output budget for a local-MoE reply: 8192 tokens so a
    reasoning block is never cut mid-thought, 16384 for a complex/auto plan."""
    return LOCAL_MOE_MAX_TOKENS_COMPLEX if complex_plan else LOCAL_MOE_MAX_TOKENS


def effective_tier(cfg) -> str:
    """The tier a run actually uses: the active profile's preset tier (or a
    top-level `tier`), falling back to the raw `tier` field. Empty when none."""
    return str(getattr(cfg, "active_tier", "") or getattr(cfg, "tier", "") or "")


def effective_creative_temperature(cfg, base_temp: float) -> float:
    """The answer temperature for a Creative/design task on a LOCAL server.

    Sways RELATIVE to the profile's calibrated baseline (`base_temp`) instead
    of a static 0.6 floor: a calibrated 0.6 Gemma becomes 0.9, while a 0.2
    tiny model only nudges to 0.4. The delta is `creative_temperature_delta`
    when set, else automatic by tier (+0.20 for tiny/small, +0.30 otherwise).
    The sway is capped at 0.95 (1.0 for an explicit delta) and never lowers
    the answer below its baseline."""
    base = float(base_temp)
    explicit = getattr(cfg, "creative_temperature_delta", None) \
        if cfg is not None else None
    if explicit is not None:
        delta = float(explicit)
    else:
        delta = 0.2 if effective_tier(cfg) in ("tiny", "small") else 0.3
    delta = min(max(delta, 0.0), 0.8)
    value = round(base + delta, 2)
    cap = 1.0 if explicit is not None else 0.95
    value = min(value, cap, 1.0)
    return max(value, base)
