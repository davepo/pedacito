"""Reasoning/thinking/effort wire-param sanitization, health/probe/error
diagnostics, retry/backoff classification, and telemetry/cache-token usage
normalization helpers shared by the LLM transport modules.

Deliberately dependency-light: it imports nothing from ``pedacito.llm.client``
(so the transport mixins can import it without a cycle) and never loads the
``requests`` package at import time (``requests`` here is the lazy
``routing._LiveRequests`` proxy).
"""
from __future__ import annotations

import re
import time
from urllib.parse import urlparse

from .routing import _is_local_moe, _is_local_server, _server_root, requests

# WP-8602a: the isolated cross-server / cross-provider thinking wire adapters.
# Re-exported here so `pedacito.llm.client` (and the `pedacito.llm` facade)
# surface the adapter API without importing the module twice.
from .thinking_wire import (  # noqa: F401
    ThinkingWirePayload,
    build_thinking_wire,
    build_thinking_wire_for_cfg,
    hosted_provider_strip_fields,
    resolve_requested_thinking_level,
    strip_unsupported_thinking_fields,
    thinking_level_is_set,
)

# Rate-limit retries (429/hosted 503) before giving up; separate from the
# local model-load wait.
_MAX_RATE_LIMIT_RETRIES = 5
_MAX_INLINE_RATE_WAIT = 120.0

# Effort values the transport knows how to send (cost routing never emits
# "default", which means "send no field").
_EFFORT_WIRE_VALUES = ("max", "high", "medium", "low", "minimal")

# Mistral-family templates raise a Jinja exception on two user messages in a
# row; Gemma has no system role. The fix is to reshape the request.
_TEMPLATE_HINTS = (
    "jinja", "roles must alternate", "conversation roles",
    "system role not supported", "only user and assistant roles",
)

# LM Studio returns 400 for both "still loading" and "failed to load", so the
# status code alone can't distinguish transient from fatal.
_LOADING = ("is loading", "loading model", "model is not loaded", "please wait")
_LOAD_FAILED = ("failed to load model", "error loading model", "no model loaded")

# HTTP 400 bodies indicating the active model/server does not accept image inputs.
_VISION_UNSUPPORTED_HINTS = (
    "image_url",
    "vision",
    "multimodal",
    "content must be a string",
    "does not support image",
    "images are not supported",
    "not a multimodal",
    "unsupported content type",
)

# Shown on a plain connection failure; the fix differs per server.
CONNECT_HELP = """\
  Cannot reach the server at {url}.
  - Is a model server actually running there?
  - LM Studio: enable "Serve on Local Network" in the Developer tab, or it
    only listens on 127.0.0.1 and a remote machine gets refused.
  - Ollama: it binds to 127.0.0.1 by default. Set OLLAMA_HOST=0.0.0.0 (or the
    machine's address) in its environment before starting it, then restart.
  - Lemonade: the OpenAI-compatible endpoint defaults to port 8000 (some
    builds use 13305), and it binds to loopback unless started with --host.
  - llama-server (llama.cpp): its OpenAI-compatible endpoint defaults to
    port 8080; pass --host 0.0.0.0 to accept connections from another machine.
  - If you're on a different machine from the server, check the URL and port
    in your config match where it's actually listening (LM Studio defaults to
    port 1234, Ollama to 11434, Lemonade to 8000/13305 and llama-server to
    8080, but any port works; `pedacito models scan` finds a server wherever
    it listens)."""

LOAD_HELP = """\
  The server found the model but could not load it. Usual causes, in order:
  1. Not enough free VRAM. Another model is probably still resident --
     unload it in your model server, or lower this model's context length.
  2. The context length is set higher than the card can hold. Try 16384 with
     K/V cache at Q8_0 and flash attention on.
  3. An incomplete or corrupt download. Re-download the model.
  4. A runtime mismatch. Try switching between ROCm and Vulkan for this model.

  Fastest way to tell: load the model by hand in the server's own UI. Whatever
  error it shows there is the real one -- the API only reports that it failed."""


_GIB = 1024 ** 3


def _positive_int(value) -> int | None:
    try:
        n = int(value)
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


def _usage_tokens(usage: dict, *names: str) -> int:
    """The first non-zero integer for any of `names`, looked up at the usage
    payload's top level and then inside `prompt_tokens_details` (providers put
    cache fields in either place)."""
    details = usage.get("prompt_tokens_details")
    if not isinstance(details, dict):
        details = {}
    for name in names:
        for source in (usage, details):
            n = _positive_int(source.get(name))
            if n:
                return n
    return 0








# --------------------------------------------------------------- thinking off
# Families spell "stop reasoning" differently. The request-side matrix:
#
#   enable_thinking=false   Qwen3/Qwen3.5, Gemma 4, Nanbeige, LiquidAI LFM3,
#                           GLM, Granite 4.2, most ChatML thinking templates
#   thinking=false          DeepSeek V3.1/V3.2, Granite 3.2, Holo2, Kimi K2.x
#                           (as a chat-template kwarg; Kimi's own API wants a
#                           top-level {"type": "disabled"} object)
#   reasoning_effort=...    Magistral/Mistral ("none" in the local template),
#                           GPT-OSS/OpenAI/Cerebras ("low", or "none" where
#                           the provider supports a true off)
#   thinking_budget=0       Seed-OSS
#   /no_think               Qwen3/SmolLM3 soft switch (prompt suffix)
#
# Local templates ignore kwargs they do not define, so a local request gets the
# union of the template spellings. Hosted APIs are stricter: only a recognised
# provider/family gets a field, and an unknown host gets none (safer than a 400).
_LOCAL_THINKING_OFF = {"enable_thinking": False, "thinking": False}

EFFORT_LEVELS = ("off", "minimal", "low", "medium", "high", "max")
EFFORT_ORDER = {level: index for index, level in enumerate(EFFORT_LEVELS)}
_EFFORT_SUFFIXES = frozenset((*EFFORT_LEVELS, "none"))


def parse_model_effort(model_spec: str) -> tuple[str, str]:
    """Split only a recognized trailing effort suffix from a model id."""
    value = str(model_spec or "")
    if "://" in value:
        return value, ""
    model, sep, suffix = value.rpartition(":")
    suffix = suffix.lower() if sep else ""
    if sep and model and suffix in _EFFORT_SUFFIXES:
        return model, "off" if suffix == "none" else suffix
    return value, ""


def resolve_effective_effort(cfg, *, inline_effort: str = "",
                             cli_effort: str = "",
                             policy_max: str = "") -> str:
    """Apply request precedence and the strictest configured/policy ceiling."""
    requested = (cli_effort or inline_effort
                 or getattr(cfg, "reasoning_effort", "default") or "default")
    requested = str(requested).strip().lower()
    if requested == "none":
        requested = "off"
    if requested in ("", "default", "auto"):
        requested = ""
    elif requested not in EFFORT_ORDER:
        requested = ""
    caps = []
    from .. import thinking as _thinking_mod
    unified_cap = _thinking_mod.max_thinking_ceiling(cfg)
    if unified_cap == "xhigh":
        unified_cap = "max"
    elif unified_cap == "on":
        unified_cap = "medium"
    for cap in (unified_cap or getattr(cfg, "max_effort_level", "high"), policy_max):
        cap = str(cap or "").strip().lower()
        if cap == "none":
            cap = "off"
        if cap in EFFORT_ORDER:
            caps.append(cap)
    ceiling = min(caps, key=EFFORT_ORDER.get) if caps else "high"
    if not requested:
        return "default" if EFFORT_ORDER[ceiling] >= EFFORT_ORDER["high"] else ceiling
    return min((requested, ceiling), key=EFFORT_ORDER.get)


def effort_transport_fields(cfg, effective_effort: str) -> tuple[dict, dict]:
    """Map a normalized effort to known provider request fields."""
    effort = str(effective_effort or "default").lower()
    if effort == "default":
        return {}, {}
    if effort == "off":
        return thinking_off_fields(cfg)
    anthropic_budgets = {
        "minimal": 1024, "low": 2048, "medium": 8192,
        "high": 16384, "max": 32768,
    }
    gemini_budgets = {
        "off": 0, "minimal": 512, "low": 2048, "medium": 8192,
        "high": 16384, "max": 24576,
    }
    host = _host_name(cfg)
    provider = str(getattr(cfg, "provider", "") or "").lower()
    if "anthropic" in host or provider == "anthropic":
        return {}, {"thinking": {
            "type": "enabled", "budget_tokens": anthropic_budgets[effort]}}
    if "googleapis.com" in host or "generativelanguage" in host \
            or provider in ("gemini", "google"):
        return {}, {"generationConfig": {"thinkingConfig": {
            "thinkingBudget": gemini_budgets[effort], "includeThoughts": True}}}
    wire_effort = "high" if effort == "max" else effort
    if wire_effort in ("minimal", "low", "medium", "high") \
            and _supports_reasoning_effort(cfg):
        top = {"reasoning_effort": wire_effort}
    else:
        top = {}
    if _is_local_server(cfg):
        model = _model_name(cfg)
        kwargs = {}
        if _is_inkling(model):
            kwargs["reasoning_effort"] = wire_effort
        elif _is_qwen_soft(model):
            kwargs["enable_thinking"] = True
            kwargs["thinking_budget"] = anthropic_budgets.get(
                effort, anthropic_budgets["high"])
        elif _is_deepseek(model):
            kwargs["thinking"] = True
            kwargs["thinking_budget"] = anthropic_budgets.get(
                effort, anthropic_budgets["high"])
        return kwargs, top
    return {}, top


def _model_name(cfg) -> str:
    """Lower-case model id with spaces/underscores normalised to hyphens, so
    the same family check works for `LFM2_5`, `LFM2.5`, and `LFM2-5`."""
    raw = (getattr(cfg, "model", "") or "").lower()
    return re.sub(r"[\s_]+", "-", raw)


def _host_name(cfg) -> str:
    try:
        return (urlparse(getattr(cfg, "base_url", "")).hostname or "").lower()
    except ValueError:
        return ""


def _has(text: str, *needles: str) -> bool:
    return any(n in text for n in needles)


def _is_qwen_soft(model: str) -> bool:
    """Qwen3/Qwen4/SmolLM3 are the families trained on the /no_think soft switch."""
    return _has(model, "qwen3", "qwen-3", "qwen4", "qwen-4", "smollm3", "smollm-3")


def _is_gemma_reasoning(model: str) -> bool:
    """Gemma 4 is the reasoning generation; Gemma 3 and older have no switch."""
    return _has(model, "gemma-4", "gemma4")


def _is_nanbeige(model: str) -> bool:
    return "nanbeige" in model


def _is_liquid_reasoning(model: str) -> bool:
    """LFM3 and LFM2.5-Thinking expose enable_thinking; older LFM2 does not."""
    return _has(model, "lfm3", "lfm-3", "lfm2.5", "lfm-2.5", "lfm2-5")


def _is_glm_reasoning(model: str) -> bool:
    return _has(model, "glm-4.5", "glm4.5", "glm-4.6", "glm4.6",
                "glm-4.7", "glm4.7", "glm-5", "glm5")


def _is_granite_reasoning(model: str) -> bool:
    return _has(model, "granite-3.2", "granite3.2",
                "granite-4", "granite4")


def _is_deepseek(model: str) -> bool:
    return "deepseek" in model


def _is_kimi(model: str) -> bool:
    return _has(model, "kimi", "moonshot")


def _is_kimi_reasoning(model: str) -> bool:
    return _has(model, "kimi-k2", "kimi-k3", "kimi-thinking")


def _is_magistral(model: str) -> bool:
    return _has(model, "magistral", "mistral-small-4", "mistral-small4",
                "mistral-medium-3.5", "mistral-medium3.5")


def _is_seed_oss(model: str) -> bool:
    return _has(model, "seed-oss", "seedoss")


def _is_gpt_oss(model: str) -> bool:
    return _has(model, "gpt-oss", "gptoss")


def _is_inkling(model: str) -> bool:
    return "inkling" in model


def _is_effort_model(model: str) -> bool:
    """Hosted models with a reasoning_effort control (not every GPT-4.x)."""
    return _has(model, "gpt-5", "gpt5", "gpt-6", "gpt6",
                "o1", "o3", "o4", "codex")


def _always_thinks(model: str) -> bool:
    """Families with no off switch. Hosted Kimi K2.7/K3 reject a disabled
    thinking object; LFM2.5-24B-A2B, GPT-OSS and Inkling-2 still reason at low effort."""
    if _has(model, "kimi-k2.7", "kimi-k3", "kimi-k2-thinking",
            "gpt-oss", "gptoss", "inkling"):
        return True
    # LFM2.5-24B-A2B: servers spell the version with a dot, a hyphen or an
    # underscore (lfm2.5 / lfm2-5 / lfm-2.5), in any case. Canonicalise so
    # every spelling of the same always-reasoning model is recognised
    # (BUG-316).
    return "lfm2524ba2b" in re.sub(r"[.\-_]", "", (model or "").lower())


def thinking_suffix_for(cfg) -> str:
    """Prompt suffix for a model whose soft switch we know (Qwen3/SmolLM3),
    or the user's explicit `thinking_suffix`. Empty when neither applies."""
    explicit = getattr(cfg, "thinking_suffix", "")
    if explicit:
        return explicit
    if _is_qwen_soft(_model_name(cfg)):
        return "/no_think"
    return ""


def _local_thinking_off(cfg) -> tuple[dict, dict]:
    model = _model_name(cfg)
    if _is_inkling(model):
        # Inkling-2's Jinja template ignores enable_thinking=False / think=False
        # (sending them inflates reasoning 3-4x), and honours
        # chat_template_kwargs.reasoning_effort="low" cleanly.
        return {"reasoning_effort": "low"}, {}
    kwargs = dict(_LOCAL_THINKING_OFF)
    top = {"think": False}
    if _is_magistral(model):
        kwargs["reasoning_effort"] = "none"
    elif _is_seed_oss(model):
        kwargs["thinking_budget"] = 0
    elif _is_gpt_oss(model):
        top["reasoning_effort"] = "low"
    if _is_kimi(model) and _always_thinks(model):
        # K2.7/K3 always reason; a false `thinking` kwarg is wrong for them.
        kwargs.pop("thinking", None)
    return kwargs, top


def _hosted_thinking_off(cfg) -> tuple[dict, dict]:
    model, host = _model_name(cfg), _host_name(cfg)
    if _is_kimi(model) or "moonshot" in host:
        # K2.5/K2.6 accept {"type": "disabled"}; K2.7/K3 always think and
        # reject a disabled object. Kimi K1.x has no thinking switch.
        if not _is_kimi_reasoning(model) or _always_thinks(model):
            return {}, {}
        return {}, {"thinking": {"type": "disabled"}}
    if _is_gpt_oss(model) or _is_inkling(model):
        return {}, {"reasoning_effort": "low"}      # no true off
    if _is_deepseek(model) or "deepseek" in host:
        if "api.deepseek.com" in host:
            return {}, {}       # the model name chooses the mode
        return {"thinking": False, "enable_thinking": False}, {}
    if "cerebras" in host:
        # Cerebras exposes reasoning_effort rather than template kwargs.
        effort = "low" if _is_gpt_oss(model) else "none"
        if _is_effort_model(model) or _is_qwen_soft(model) \
                or _is_gemma_reasoning(model) or _is_gpt_oss(model):
            return {}, {"reasoning_effort": effort}
    if ("dashscope" in host or "aliyuncs" in host) and _is_qwen_soft(model):
        return {}, {"enable_thinking": False}      # DashScope's spelling
    if "openai" in host and _is_effort_model(model):
        return {}, {"reasoning_effort": "low"}
    if _is_qwen_soft(model) or _is_gemma_reasoning(model) \
            or _is_nanbeige(model) or _is_liquid_reasoning(model) \
            or _is_glm_reasoning(model) or _is_granite_reasoning(model):
        return {"enable_thinking": False}, {}
    return {}, {}


def thinking_off_fields(cfg) -> tuple[dict, dict]:
    """(chat_template_kwargs, top-level fields) asking for non-thinking mode.

    Local servers (loopback, LAN, Tailscale/CGNAT, or explicit local runtime
    providers such as lemonade/ollama/llama.cpp) get every template spelling;
    hosted APIs get only the field their provider/family is known to accept.
    An unknown hosted model gets nothing, because a strict API would 400 on
    an unknown field."""
    if _is_local_server(cfg):
        return _local_thinking_off(cfg)
    return _hosted_thinking_off(cfg)


# A constrained-JSON verdict costs one round-trip to probe; remembering it per
# server+model keeps repeat runs consistent and skips the probe.








# Engine-level JSON enforcement needs to know, per endpoint, which
# structured-output tiers that endpoint actually accepts. A 400 naming
# response_format flips the tier off for (base_url, model) for the rest of
# the process, so the retry and every later call start at the highest tier
# the server can honour: json_schema -> json_object -> plain prompt.
# (server_modes.json above remembers the probed grammar verdict across runs;
# this cache learns it mid-run, from live traffic, without any probe.)








# Local-inference payload acceleration. `cache_prompt` tells a
# llama.cpp-style server to keep the prompt's KV prefix resident between the
# step calls that replay an almost identical long gathering context, and
# `prompt_lookup_num_tokens` switches on n-gram speculative decoding. Both are
# top-level extension keys that only self-hosted endpoints understand; a 400/422
# arriving with one of them attached flips that capability off for
# (base_url, model) for the rest of the process and the request is re-sent
# without it (same learn-from-live-traffic shape as _JSON_CAPS above).

# The two extension keys, and the capability name each one maps to.










# Real self-host ranges: RFC1918 plus carrier-grade NAT (a homelab behind a
# CGNAT gateway is still the user's box), and IPv6 unique-local addresses.
# The canonical predicate lives in config._endpoint_is_local; this module just
# delegates so every caller agrees on what "local" means.







def _supports_reasoning_effort(cfg) -> bool:
    """Whether a configured reasoning_effort may be sent to this endpoint.

    Local-MoE servers expose it natively; hosted APIs get it only for the
    families that document the field, so a strict API is never sent an
    unknown key."""
    if _is_local_moe(cfg):
        return True
    if _is_local_server(cfg):
        # Dense local runtimes vary: only the families with a native control.
        model = _model_name(cfg)
        return _is_effort_model(model) or _is_gpt_oss(model) \
            or _is_inkling(model) or _is_qwen_soft(model) \
            or _is_gemma_reasoning(model)
    model = _model_name(cfg)
    return _is_effort_model(model) or _is_gpt_oss(model) \
        or _is_inkling(model) or _is_qwen_soft(model) \
        or _is_gemma_reasoning(model) \
        or _is_deepseek(model) or _has(model, "reasoner", "thinking", "qwq")


# Sampling keys a hosted provider tunes per model itself; pedacito omits
# them unless the user opts in (send_temperature_to_hosted) or pins a value
# (hosted_temperature). Local servers always keep the configured values.
_HOSTED_SAMPLING_KEYS = frozenset({
    "temperature", "top_p", "top_k", "min_p", "repeat_penalty",
})


def _hosted_sampling(cfg) -> tuple[bool, float | None]:
    """(hosted, pinned) for the request's endpoint. `hosted` is True for a
    remote API (loopback and LAN count as local): its sampler keys
    (top_p/top_k/min_p/repeat_penalty) are always stripped, and its
    temperature is omitted unless the user opts in or pins one. `pinned` is a
    temperature the profile fixed for hosted endpoints; it wins over phase
    overrides. Local servers answer (False, None) and keep every value."""
    from .. import roles
    try:
        hosted = roles.profile_is_hosted(
            cfg, getattr(cfg, "active_profile", "") or "")
    except Exception:
        hosted = False
    if not hosted:
        return False, None
    pinned = getattr(cfg, "hosted_temperature", None)
    return True, (float(pinned) if pinned is not None else None)


def _omit_hosted_temp(cfg, hosted: bool, pinned: float | None) -> bool:
    """True when a hosted request should carry NO temperature key: neither a
    pinned value nor the send_temperature_to_hosted opt-in is present."""
    return hosted and pinned is None \
        and not getattr(cfg, "send_temperature_to_hosted", False)


def unload_model(client) -> str:
    """Ask a LOCAL server to evict `client`'s model from VRAM, so the next
    model can load on the same card (the clean handoff of specialist
    routing, TECHNIQUES.md #50). Returns the model id when the server
    acknowledged the unload, else "" -- the caller proceeds to warmup()
    either way, which loads the new model and surfaces any real failure.

    Specialist handoffs delegate to `servers.unload_server_model`, which
    speaks each runtime's native lifecycle endpoint (Lemonade
    ``{"model_name": ...}`` on ``/v1/unload``, Strata/Avalon ``/v1/unload``,
    llama-server ``/models/unload``) with the profile's own key/env threaded
    through. A lease veto (``skipped``) is final: the legacy spellings are
    NOT tried after it, so a specialist handoff can never evict a model an
    active session holds (ARCH-14). When the control plane has no answer,
    the legacy best-effort spellings are tried: Ollama
    ``POST /api/generate {"keep_alive": 0}`` and LM Studio
    ``POST /api/v0/models/unload``. Hosted APIs are never touched.
    """
    cfg = getattr(client, "cfg", None)
    if cfg is None or not _is_local_server(cfg):
        return ""
    model = str(getattr(cfg, "model", "") or "")
    if not model:
        return ""
    root = _server_root(cfg.base_url)
    headers = getattr(client, "headers", None) or {}
    from .. import servers as servers_mod
    server = {"base_url": str(getattr(cfg, "base_url", "") or ""),
              "provider": str(getattr(cfg, "provider", "") or ""),
              "api_key": str(getattr(cfg, "api_key", "") or ""),
              "api_key_env": str(getattr(cfg, "api_key_env", "") or "")}
    try:
        result = servers_mod.unload_server_model(server, model, config=cfg)
    except Exception:
        result = {}
    if result.get("ok"):
        return model
    if result.get("skipped"):
        # The lease manager refused the unload (leased / pinned / guarded).
        # Respect the veto: falling through to the raw endpoints below would
        # evict the model from under the active session anyway.
        return ""
    for url, payload in (
            (root + "/api/v1/unload", {"model": model}),
            (root + "/api/v0/models/unload", {"model": model}),
            (root + "/api/generate", {"model": model, "keep_alive": 0})):
        try:
            r = requests.post(url, headers=headers, json=payload, timeout=2)
        except Exception:
            continue
        try:
            if r.status_code == 200:
                return model
        finally:
            _close(r)
    return ""


def _cancel_if(cancel_event) -> None:
    """Raise ``CancelledError`` when ``cancel_event`` is set (or callable and
    returns True). No-op when ``cancel_event`` is None. Checked before every
    unload/load in a swap so a Stop leaks zero leases (M9 / LH2)."""
    if cancel_event is None:
        return
    try:
        if hasattr(cancel_event, "is_set"):
            cancelled = bool(cancel_event.is_set())
        elif callable(cancel_event):
            cancelled = bool(cancel_event())
        else:
            cancelled = False
    except Exception:
        cancelled = False
    if cancelled:
        from .errors import CancelledError
        raise CancelledError("swap cancelled (Stop pressed)")


def verify_residency_freed(base_url: str, model_id: str) -> bool:
    """Adapter verification that a LOCAL model is no longer resident.

    Re-probes the server's ``loaded_models`` (the same listing the unload
    handshake uses) and returns True only when ``model_id`` is absent. Never
    assumes an HTTP 200 from the unload endpoint actually freed VRAM
    (LH2 / W096). A probe failure returns False: unverifiable is not freed,
    so a caller that needs certainty treats the swap as unconfirmed rather
    than safe.
    """
    try:
        from .. import servers as servers_mod
        state = servers_mod._probe_server(
            {"base_url": str(base_url or ""), "provider": ""})
    except Exception:
        return False
    loaded = [str(m) for m in (state.get("loaded_models") or []) if m]
    return str(model_id or "") not in loaded


def verified_unload_model(client, *, cancel_event=None, verify_eviction=None,
                          reason: str = "model_swap") -> dict:
    """Unload `client`'s LOCAL model and VERIFY residency actually freed.

    Returns a structured dict (never raises):
        ``{"ok", "model", "unloaded", "verified", "skipped", "error"}``

    ``ok`` is True only when the model was evicted AND residency was confirmed
    freed by an adapter re-check, per LH2: an HTTP 200 from the unload endpoint
    is NOT taken as proof VRAM was freed. ``invalidate_readiness`` (from
    ``pedacito.llm.transports.local``) is called on every confirmed unload per
    ``readiness_invalidation_contract.md``. ``verify_eviction`` overrides the
    adapter check (injectable seam for tests): it receives
    ``(base_url, model_id)`` and returns True when residency is gone.
    """
    cfg = getattr(client, "cfg", None)
    model = str(getattr(cfg, "model", "") or "") if cfg is not None else ""
    base_url = str(getattr(cfg, "base_url", "") or "") if cfg is not None else ""
    if cfg is None or not _is_local_server(cfg) or not model:
        return {"ok": True, "model": model, "unloaded": False,
                "verified": True, "skipped": True, "error": ""}
    _cancel_if(cancel_event)
    # Resolve the unload through the package facade (`pedacito.llm.unload_model`)
    # so a monkeypatched unload seam (tests, callers) is honoured.
    from . import unload_model as _unload_impl
    unloaded = _unload_impl(client)
    if not unloaded:
        # Refused (lease veto / pin / guard) or the endpoint failed.
        return {"ok": False, "model": model, "unloaded": False,
                "verified": False, "skipped": True,
                "error": "unload refused or failed"}
    if verify_eviction is not None:
        try:
            verified = bool(verify_eviction(base_url, model))
        except Exception:
            verified = False
    else:
        verified = verify_residency_freed(base_url, model)
    if verified:
        try:
            from .transports.local import invalidate_readiness
            invalidate_readiness(base_url, model, reason=reason)
        except Exception:
            pass
    return {"ok": verified, "model": model, "unloaded": True,
            "verified": verified, "skipped": False,
            "error": "" if verified else "residency not confirmed freed"}






# Tiny step-shaped schema for `config --doctor`'s structured-output probes.

# Representative prose+code sample for tokenizer calibration; token density
# differs per model family, so the server's own count beats a fixed 3.6.


# Reasoning models emit a thinking block before the answer. Some runtimes move
# it to a separate field, some leave it inline in `content`; an unstripped
# block breaks JSON parsing and lands in the answer text. Families spell the
# block differently, so strip every known delimiter rather than assuming one
# family's spelling:
#   angle-bracket reasoning tags   Qwen3, Phi-4-reasoning, distillations
#   <thinking> / <reasoning>       other ChatML templates
#   [THINK]...[/THINK]             Magistral / Mistral Small 4
#   <seed:think>...</seed:think>   Seed-OSS
#   <|channel|>analysis...         GPT-OSS harmony (handled separately)
#   <|channel>thought...           Gemma 4 (handled separately)
# The content may also arrive in reasoning_content / reasoning / thinking
# fields; extract_content() and the stream collector read those.
# An unterminated block: the model ran out of tokens mid-thought. Drop from
# the opening tag to EOF, keeping any prose before it.
# Some templates emit only the closing marker when the runtime already routed
# the thinking text to a separate field.

# Magistral uses literal [THINK] special tokens; Seed-OSS uses XML-ish tags
# and may add a self-reflection marker inside the block.

# Some chat templates (LFM2.5 on Lemonade) emit a tool-call attempt as plain
# text wrapped in pipe sentinels: <|tool_call_start|>[read(...)]<|tool_call_end|>.
# It is neither an answer nor an edit block; left in, it is stored and echoed
# as the assistant reply and fed into the next turn (BUG-317). Drop the whole
# span, then an unterminated start (cut mid-call), then any stray sentinel.

# GPT-OSS harmony: <|channel|>analysis<|message|>...<|end|>. Servers with a
# reasoning parser move the analysis channel to reasoning_content; a raw
# llama.cpp stream leaves it in content, so pull out the final channel.

# Gemma 4's thought channel uses <|channel>thought ... <channel|> (note the
# pipes differ from GPT-OSS harmony). A server without a Gemma parser leaves
# the whole block in content, and even non-thinking 12B/26B/31B models emit an
# empty one.
# Gemma's delimiters are <|turn>/<turn|>, <|channel>/<channel|>, and
# <|think|>; do NOT use a generic angle-tag reasoning pattern here -- that is
# a separate, fully paired tag handled later.

# Native tool-call syntax in the answer phase means the model ignored "no
# tools here". A few are tolerated (recovery honours up to four reads), but a
# stream that keeps emitting them is a degenerate loop; stop it at six.

# Degenerate answer loops repeat a whole paragraph verbatim until the context
# dies (the reported "same answer over and over" defect). A KMP period test on
# the whitespace-collapsed stream tail catches it while the reply is still
# cheap to discard. The 80-char cycle floor keeps legitimate short refrains
# (list markers, repeated JSON keys) out; the pacing bounds the cost.
# Cap on the live reasoning/content buffers handed to the GUI drawer and the
# TUI status line: a runaway reply must not grow process memory without bound.

# Degenerate edit loops re-emit the SAME completed edit block under changing
# `--- FILE: ... L<n>-<m>` headers, so the verbatim tail test never trips
# (BUG-215): census the completed SEARCH/REPLACE and SYMBOL blocks in the
# stream tail and stop once one substantial block has been delivered three
# times. Short blocks are exempt -- the same one-line import landing in three
# files is a legitimate refactor, not a loop.












# Opaque reasoning is replayed to the provider on the next tool-call turn, so
# it is an outbound path like any other.  These helpers keep the existing
# secret guard covering it without ever writing the text to a log.
# Streaming inline-reasoning support. A token stream can split `<think>` (or
# `<thinking>` / `<reasoning>`) across arbitrary chunk boundaries, so a plain
# regex on each delta would leak half a tag into the visible answer. The
# splitter below holds only a possible partial tag suffix between chunks and
# returns (reasoning, content) text for every delta.

























# One density constant for every estimate in the package (fit math, config
# warnings, chunk token guards); a calibrated client overrides it per model.
# Chat templates wrap every message in role markers; ~4 tokens each plus a
# few for the reply primer. Counting only `len(content)` undercounts a long
# agent conversation by hundreds of tokens.
# Conservative per-image token estimate for context-window budgeting.










def one_shot_completion(client, messages: list[dict], max_tokens: int,
                        *, stream: bool = False,
                        disable_thinking: bool | None = None,
                        thinking_level: str | None = None) -> str:
    """One completion request with no retry, trim or continuation logic.

    The public entry point for tooling that needs a single request (the speed
    probe): it delegates to :meth:`LLMClient.complete_once`. Duck-typed test
    doubles that predate that method expose the equivalent single-request
    path; they stay supported here rather than in the caller.
    """
    run = getattr(client, "complete_once", None)
    if callable(run):
        return run(messages, max_tokens=max_tokens, stream=stream,
                   disable_thinking=disable_thinking,
                   thinking_level=thinking_level)
    return client._chat_once(messages, max_tokens=max_tokens, stream=stream,
                             disable_thinking=disable_thinking,
                             thinking_level=thinking_level)




# Structural request keys a user `sampler` table must never override: they
# would defeat the output cap, the grammar, or the streaming protocol.
_PROTECTED_SAMPLER_KEYS = frozenset({
    "model", "messages", "stream", "max_tokens", "max_completion_tokens",
    "response_format", "tools", "tool_choice", "functions", "function_call",
    "stream_options", "n",
})

# A 400 body that says the PROMPT overflowed the window (as opposed to any
# unrelated 400 that merely contains the word "exceeds").
_CONTEXT_OVERFLOW_RE = re.compile(
    r"context[ _-]?(?:length|window|size)|\bn_ctx\b|ctx_len|too many tokens|"
    r"prompt is too long|input is too long|maximum (?:context|prompt)|"
    r"exceed\w*[^.\n]{0,60}\bcontext\b|\bcontext\b[^.\n]{0,60}exceed|"
    r"reduce the length of the (?:messages|prompt|input)|"
    r"context_length_exceeded|tokens? (?:in|of) (?:the )?(?:prompt|input|request)"
    r"[^.\n]{0,40}(?:exceed|over|more than)",
    re.IGNORECASE)

# Pool one connection set per client; tests (and users) may monkeypatch
# `requests.post` / `time.sleep`, so patched functions are honoured. The
# `requests` package is resolved lazily (through routing._LiveRequests), so
# importing this module never loads it; `_real_post()` captures the genuine
# `requests.post` once, on first use.
_REAL_POST = None
_REAL_SLEEP = time.sleep


def _real_post():
    """The genuine `requests.post` function, resolved lazily so importing this
    module never loads the `requests` package. `requests.api.post` is immune to
    the common ``monkeypatch.setattr("...requests.post", ...)`` trick (which
    replaces the package's re-export), so this stays the real function while
    the live `requests.post` name reads the patched one."""
    global _REAL_POST
    if _REAL_POST is None:
        import requests.api as _api
        _REAL_POST = _api.post
    return _REAL_POST

_OOM_MARKERS = (
    "cudamalloc",
    "out of memory",
    "hiperror",
    "ggml_assert",
    "vk::outofdevicememoryerror",
)


def _oom_hint(text: str) -> str:
    """Actionable hint when a server 500 or dropped stream indicates GPU/VRAM OOM."""
    low = (text or "").lower()
    if not any(marker in low for marker in _OOM_MARKERS):
        return ""
    return (
        "\n  Likely GPU/VRAM out-of-memory on the model server. "
        "Try lowering `context_tokens` (e.g. 16384 or 8192) or setting "
        '`k_cache_quant = "q8_0"` in your profile/server config.'
    )


def _append_message_text(msg: dict, addition: str) -> None:
    """Append `addition` to `msg['content']` whether it is str, list, or None."""
    content = msg.get("content")
    if isinstance(content, str):
        msg["content"] = content + addition
    elif isinstance(content, list):
        parts = [dict(p) if isinstance(p, dict) else p for p in content]
        for idx in range(len(parts) - 1, -1, -1):
            if isinstance(parts[idx], dict) and parts[idx].get("type") == "text":
                parts[idx]["text"] = str(parts[idx].get("text") or "") + addition
                break
        else:
            parts.append({"type": "text", "text": addition.lstrip("\n")})
        msg["content"] = parts
    elif content is None:
        msg["content"] = addition.lstrip("\n")




def _close(response) -> None:
    """Close a response on every path; mocks without close() are fine."""
    try:
        response.close()
    except Exception:
        pass
