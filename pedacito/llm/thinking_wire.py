"""WP-8602a: cross-server & cross-provider thinking wire adapters.

One isolated, dependency-light module that translates canonical thinking levels
(``default``, ``off``, ``on``, ``low``, ``medium``, ``high``, ``xhigh``) into the
exact request fields each endpoint accepts -- and that knows, per endpoint,
which vendor-specific fields must *never* appear on the wire.

The public surface is intentionally small and easy to exercise directly (the
WP-8602b contract matrix imports these names) *and* through the HTTP
transports:

* :class:`ThinkingWirePayload` -- one canonical result (top-level fields,
  ``chat_template_kwargs``, an optional prompt suffix, an optional model
  override, the fields to strip, the effective level, the mechanism used, and
  an honest UI hint).
* :func:`resolve_requested_thinking_level` -- the single precedence-ordered
  resolver shared by every caller (unified WP-8603 fields *and* the legacy
  ``disable_thinking`` / ``reasoning_effort`` spellings).
* :func:`build_thinking_wire` -- the dispatcher that picks one per-server /
  per-provider adapter.
* :func:`strip_unsupported_thinking_fields` -- the centralized sanitizer every
  transport calls right before dispatch.

The module imports nothing from the rest of ``pedacito.llm`` at module level
(only ``pedacito.thinking``, which is pure stdlib), so it can be imported by
``diagnostics.py`` without a cycle.  All heavier imports (``providers``,
``servers``, the model-card load) happen lazily inside functions.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .. import thinking

# Canonical concrete-level order (mirrors pedacito.thinking._LEVEL_INDEX).
_LEVEL_ORDER = ("off", "on", "low", "medium", "high", "xhigh")
_LEVEL_INDEX = {level: index for index, level in enumerate(_LEVEL_ORDER)}

# Every vendor-specific thinking field known across the matrix.  A field not
# explicitly allowed by an adapter's ``allowed_keys`` is stripped by
# :func:`strip_unsupported_thinking_fields` before dispatch.
_VENDOR_THINKING_FIELDS = frozenset({
    "enable_thinking",
    "chat_template_kwargs",
    "think",
    "thinking",
    "thinking_budget",
    "thinkingConfig",
    "generationConfig",
    "preserve_thinking",
    "reasoning_effort",
    "reasoning",
})

# All vendor fields, as an ordered tuple (used as a whole-payload strip list).
_ALL_VENDOR_FIELDS = (
    "enable_thinking", "chat_template_kwargs", "think", "thinking",
    "thinking_budget", "thinkingConfig", "generationConfig",
    "preserve_thinking", "reasoning_effort", "reasoning",
)

# Canonical level -> OpenAI ``reasoning_effort`` wire spelling.  ``xhigh`` is
# not a valid effort value on any OpenAI-compatible surface, so it collapses to
# ``"high"``; ``on`` (toggle "just think") collapses to ``"medium"``.
_EFFORT_WIRE = {
    "off": "none", "on": "medium", "low": "low", "medium": "medium",
    "high": "high", "xhigh": "high",
}

# Token-budget tiers for the providers that take a budget rather than a level.
_GEMINI_BUDGET = {"low": 2048, "medium": 8192, "high": 16384, "xhigh": 24576}
_ANTHROPIC_BUDGET = {"low": 2048, "medium": 6144, "high": 12288, "xhigh": 24576}
_QWEN_BUDGET = {"low": 2048, "medium": 8192, "high": 16384, "xhigh": 24576}

# Level-independent denylists for the native hosted OpenAI-compatible APIs: the
# vendor thinking fields each API never accepts, regardless of the requested
# level.  Each hosted adapter below uses its constant, and the legacy
# effort/disable_thinking path (openai_compat) reuses them via
# :func:`hosted_provider_strip_fields` to drop a field its helper emitted that
# the strict API would reject (e.g. ``reasoning_effort`` on DeepSeek/DashScope,
# a ``chat_template_kwargs`` block on Z.ai/Moonshot).  Generic OpenAI-compat
# gateways are absent here and stay lenient (they honour the template spellings).
_DEEPSEEK_STRIP = ("chat_template_kwargs", "reasoning_effort", "think",
                   "thinkingConfig", "thinking_budget", "preserve_thinking",
                   "enable_thinking", "generationConfig")
_QWEN_STRIP = ("chat_template_kwargs", "think", "thinking", "thinkingConfig",
               "preserve_thinking", "reasoning_effort", "generationConfig")
_ZAI_STRIP = ("enable_thinking", "chat_template_kwargs", "reasoning_effort",
              "think", "thinking_budget", "thinkingConfig", "generationConfig",
              "preserve_thinking")
_MOONSHOT_STRIP = ("enable_thinking", "chat_template_kwargs", "reasoning_effort",
                   "think", "thinking_budget", "thinkingConfig",
                   "generationConfig", "preserve_thinking")
_OPENAI_STRIP = ("enable_thinking", "chat_template_kwargs", "think", "thinking",
                 "thinking_budget", "thinkingConfig", "generationConfig",
                 "preserve_thinking")
# OpenRouter's z-ai/glm-* endpoints accept the standard top-level
# ``reasoning_effort`` dial, so reasoning_effort must never be stripped.
_OPENROUTER_GLM_STRIP = ("enable_thinking", "chat_template_kwargs", "think",
                         "thinking", "thinking_budget", "thinkingConfig",
                         "generationConfig", "preserve_thinking")
_OPENROUTER_GLM_EFFORT = {
    "off": "none", "on": "medium", "low": "low", "medium": "medium",
    "high": "high", "xhigh": "high",
}

_HOSTED_PROVIDER_STRIP = {
    "deepseek": _DEEPSEEK_STRIP,
    "qwen": _QWEN_STRIP,
    "zai": _ZAI_STRIP,
    "moonshot": _MOONSHOT_STRIP,
    "openai": _OPENAI_STRIP,
}


def hosted_provider_strip_fields(provider_id: str) -> tuple[str, ...]:
    """The level-independent vendor-field denylist for a native hosted API.

    Returns the empty tuple for local servers and generic gateways, which keep
    the template spellings their runtimes honour.
    """
    return _HOSTED_PROVIDER_STRIP.get(str(provider_id or "").strip().lower(), ())


@dataclass
class ThinkingWirePayload:
    """One resolved thinking wire plan for a specific endpoint.

    All fields are merged/read by the transports; nothing here is sent unless a
    transport applies it.  ``strip_fields`` is the defensive denylist handed to
    :func:`strip_unsupported_thinking_fields` so a leaked vendor key can never
    reach a strict endpoint.
    """

    top_level: dict[str, Any] = field(default_factory=dict)
    chat_template_kwargs: dict[str, Any] = field(default_factory=dict)
    prompt_suffix: str = ""
    model_override: str = ""
    strip_fields: tuple[str, ...] = ()
    effective_level: str = "default"
    mechanism: str = "none"
    ui_hint: str = ""

    @property
    def sends_fields(self) -> bool:
        """True when this plan emits anything on the wire (fields/suffix/model)."""
        return bool(self.top_level or self.chat_template_kwargs
                    or self.prompt_suffix or self.model_override)


# --------------------------------------------------------------------------
# Level resolution
# --------------------------------------------------------------------------

def _concrete(value: Any) -> str:
    """Fold ``value`` to a canonical concrete level, or ``""`` when unset."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "on" if value else "off"
    text = str(value).strip().lower()
    if text in ("", "default", "auto"):
        return ""
    level = thinking.normalize_level(text)
    return level if level in _LEVEL_INDEX else ""


def thinking_level_is_set(value: Any) -> bool:
    """True when ``value`` names a concrete (non-``default``) canonical level."""
    return _concrete(value) != ""


def _max_ceiling(cfg) -> str:
    """The strictest configured max level (``max_thinking_level`` /
    ``max_effort_level``), as a canonical level or ``""``."""
    return thinking.max_thinking_ceiling(cfg)


def _cap_to_max(level: str, cfg) -> str:
    """Clamp ``level`` down to the configured max ceiling, if any."""
    ceiling = _max_ceiling(cfg)
    if (level in _LEVEL_INDEX and ceiling
            and _LEVEL_INDEX[level] > _LEVEL_INDEX[ceiling]):
        return ceiling
    return level


def resolve_requested_thinking_level(
    cfg,
    *,
    thinking_level: str | None = None,
    disable_thinking: bool | None = None,
    inline_effort: str = "",
) -> str:
    """Resolve the *requested* canonical thinking level, precedence-first.

    1. explicit per-call ``thinking_level`` override;
    2. explicit per-call ``disable_thinking=True`` -> ``"off"`` (and an
       explicit ``False`` -> ``"on"`` unless a concrete level is set below);
    3. ``inline_effort`` override;
    4. ``cfg.thinking_level`` (unified WP-8603 field) when concrete;
    5. ``cfg.disable_thinking == True`` -> ``"off"`` (unless the caller passed
       an explicit ``disable_thinking``);
    6. ``cfg.reasoning_effort`` (legacy field) when concrete;
    7. ``"default"``.

    The result is capped by ``max_thinking_level`` / ``max_effort_level``.
    """
    # 1. per-call unified override
    level = _concrete(thinking_level)
    if level:
        return _cap_to_max(level, cfg)

    # 2. per-call toggle
    explicit_on = disable_thinking is False
    if disable_thinking is True:
        return _cap_to_max("off", cfg)

    # 3. inline effort override
    level = _concrete(inline_effort)
    if level:
        return _cap_to_max(level, cfg)

    # 4. unified config field
    level = _concrete(getattr(cfg, "thinking_level", "default"))
    if level:
        return _cap_to_max(level, cfg)

    # 5. legacy config toggle (skipped when the caller overrode it explicitly)
    if not explicit_on and bool(getattr(cfg, "disable_thinking", False)):
        return _cap_to_max("off", cfg)

    # 6. legacy effort field
    level = _concrete(getattr(cfg, "reasoning_effort", "default"))
    if level:
        return _cap_to_max(level, cfg)

    # Explicit per-call ``disable_thinking=False`` -> "on" unless a concrete
    # level was already set above.
    if explicit_on:
        return _cap_to_max("on", cfg)

    return "default"


# --------------------------------------------------------------------------
# Context resolution (lazy, offline-safe)
# --------------------------------------------------------------------------

def _model_id(cfg) -> str:
    return str(getattr(cfg, "model", "") or "").strip().lower()


def _provider_id(cfg) -> str:
    """The canonical provider id for a config (alias-aware, host fallback)."""
    try:
        from .. import providers
    except Exception:
        return ""
    label = str(getattr(cfg, "provider", "") or "").strip().lower()
    base = str(getattr(cfg, "base_url", "") or "")
    provider = providers.provider_by_id(label) if label else None
    if provider is None:
        provider = providers.provider_for(base, _model_id(cfg))
    pid = (provider.id if provider is not None else "") or ""
    if pid == "openai-responses":
        pid = "openai"
    return pid


def _server_kind_for(cfg) -> str:
    """The local runtime kind (``lemonade``/``ollama``/...), else ``"custom"``."""
    label = str(getattr(cfg, "provider", "") or "").strip().lower()
    base = str(getattr(cfg, "base_url", "") or "")
    try:
        from .. import servers
        return servers._kind_for("", label, base)
    except Exception:
        return "custom"


def _resolve_spec(cfg) -> thinking.ThinkingSpec:
    """Resolve the model's thinking capability spec, never raising."""
    try:
        return thinking.resolve_thinking_spec(
            _model_id(cfg),
            base_url=str(getattr(cfg, "base_url", "") or ""),
            provider=str(getattr(cfg, "provider", "") or ""),
            server_kind=str(getattr(cfg, "server_kind", "") or ""),
            cfg=cfg)
    except Exception:
        return thinking.ThinkingSpec(mode="none")


def _wire_context(cfg, spec, server_kind, provider_id):
    """Fill in any missing (provider_id, server_kind, spec) from ``cfg``."""
    if not provider_id:
        provider_id = _provider_id(cfg)
    provider_id = str(provider_id).strip().lower()
    if not server_kind:
        server_kind = _server_kind_for(cfg)
    server_kind = str(server_kind).strip().lower()
    if spec is None:
        spec = _resolve_spec(cfg)
    return provider_id, server_kind, spec


# --------------------------------------------------------------------------
# Small adapters helpers
# --------------------------------------------------------------------------

def _payload(effective: str, mechanism: str, strip_fields: tuple[str, ...],
             ui_hint: str = "", top: dict | None = None,
             kwargs: dict | None = None, suffix: str = "",
             override: str = "") -> ThinkingWirePayload:
    return ThinkingWirePayload(
        top_level=dict(top or {}),
        chat_template_kwargs=dict(kwargs or {}),
        prompt_suffix=suffix,
        model_override=override,
        strip_fields=tuple(strip_fields),
        effective_level=effective,
        mechanism=mechanism,
        ui_hint=ui_hint,
    )


def _is_qwen_family(model: str) -> bool:
    m = str(model or "")
    return any(token in m for token in
               ("qwen3", "qwen-3", "qwen4", "qwen-4", "smollm3", "smollm-3"))


def _is_gemini_modern(model: str) -> bool:
    return any(token in model for token in
               ("gemini-3", "gemini3", "gemini-4", "gemini4"))


def _wants_prompt_suffix(cfg, spec, model: str) -> bool:
    if str(spec.wire_hint or "") == "prompt_suffix":
        return True
    if getattr(cfg, "thinking_suffix", ""):
        return True
    return _is_qwen_family(model)


def _suffix_for(cfg, effective: str) -> str:
    explicit = str(getattr(cfg, "thinking_suffix", "") or "")
    if explicit:
        return explicit
    if effective == "off":
        return "/no_think"
    if effective == "on":
        return "/think"
    return ""


# --------------------------------------------------------------------------
# Local server adapters
# --------------------------------------------------------------------------

def _effort_for_spec(effective: str, spec) -> str:
    """Map canonical level to wire `reasoning_effort`, preserving literal
    `xhigh` when the model's `reasoning_effort` chat template explicitly
    advertises it (e.g. Qwen4 `low/high/xhigh`, Qwen3.8/DaisyRose
    `low/medium/xhigh`, or a live-verified card)."""
    levels = tuple(getattr(spec, "levels", ()) or ())
    if (effective == "xhigh"
            and "xhigh" in levels
            and str(getattr(spec, "wire_hint", "") or "") == "reasoning_effort"
            and (bool(getattr(spec, "verified", False))
                 or "medium" not in levels
                 or "high" not in levels)):
        return "xhigh"
    return _EFFORT_WIRE.get(effective, "medium")


def _lemonade_wire(cfg, effective: str, spec) -> ThinkingWirePayload:
    strip = ("think", "thinkingConfig", "generationConfig", "thinking_budget",
             "thinking", "preserve_thinking")
    top: dict = {}
    kwargs: dict = {}
    mode = spec.mode
    if effective == "off":
        if mode == "always_on_levels":
            top["reasoning_effort"] = "low"
        else:
            top["enable_thinking"] = False
            kwargs["enable_thinking"] = False
            if mode == "levels" or str(getattr(spec, "wire_hint", "")) == "reasoning_effort":
                top["reasoning_effort"] = "none"
    elif mode == "always_on_levels":
        top["reasoning_effort"] = _effort_for_spec(effective, spec)
    elif mode == "toggle":
        top["enable_thinking"] = True
        kwargs["enable_thinking"] = True
    else:  # "levels"
        top["enable_thinking"] = True
        kwargs["enable_thinking"] = True
        top["reasoning_effort"] = _effort_for_spec(effective, spec)
    return _payload(effective, "lemonade_reasoning", strip, top=top, kwargs=kwargs)


def _ollama_wire(cfg, effective: str, spec,
                 endpoint_kind: str) -> ThinkingWirePayload:
    if endpoint_kind == "ollama_native":
        strip = ("chat_template_kwargs", "enable_thinking", "reasoning_effort",
                 "thinking_budget", "thinking", "preserve_thinking",
                 "thinkingConfig", "generationConfig")
        top: dict = {}
        if effective == "off":
            top["think"] = False
        elif effective == "on":
            top["think"] = True
        elif effective in ("low", "medium", "high"):
            top["think"] = effective
        elif effective == "xhigh":
            top["think"] = "high"
        return _payload(effective, "ollama_think", strip, top=top)

    # OpenAI-compatible /v1/chat/completions: keep it 100% clean.
    strip = ("think", "chat_template_kwargs", "enable_thinking",
             "thinking_budget", "thinking", "preserve_thinking",
             "thinkingConfig", "generationConfig")
    top = {}
    if effective == "off":
        top["reasoning_effort"] = "none"
    elif effective in ("low", "medium", "high"):
        top["reasoning_effort"] = effective
    elif effective == "xhigh":
        top["reasoning_effort"] = _effort_for_spec(effective, spec)
    # "on" for a toggle model sends no field on the OpenAI-compat surface:
    # Ollama toggles thinking server-side / via the native `think` param, and
    # reasoning_effort="medium" would be a foreign dial (pinned contract).
    return _payload(effective, "reasoning_effort", strip, top=top)


def _llamacpp_wire(cfg, effective: str, spec) -> ThinkingWirePayload:
    strip = ("think", "thinkingConfig", "generationConfig", "thinking_budget",
             "thinking", "preserve_thinking")
    top: dict = {}
    kwargs: dict = {}
    hint = ""
    if effective == "off":
        kwargs["enable_thinking"] = False
        if spec.mode == "levels" or str(getattr(spec, "wire_hint", "")) == "reasoning_effort":
            top["reasoning_effort"] = "none"
        hint = "llama-server also supports --reasoning off at startup"
    elif effective == "on":
        kwargs["enable_thinking"] = True
        hint = "llama-server also supports --reasoning on at startup"
    elif effective in ("low", "medium", "high", "xhigh"):
        top["reasoning_effort"] = _effort_for_spec(effective, spec)
    return _payload(effective, "llamacpp_template_kwargs", strip, hint,
                    top=top, kwargs=kwargs)


def _lmstudio_wire(cfg, effective: str, spec) -> ThinkingWirePayload:
    strip = ("think", "thinkingConfig", "generationConfig", "thinking_budget",
             "thinking")
    server_toggle = (str(spec.wire_hint or "") == "server_toggle_only"
                     or (not spec.verified
                         and str(spec.wire_hint or "") == "server_toggle_only"))
    if server_toggle:
        return _payload(
            effective, "server_toggle_only", strip,
            ui_hint=("This model's thinking is toggled server-side; set it in "
                     "LM Studio's model settings."))
    top: dict = {}
    kwargs: dict = {}
    if effective == "off":
        top["reasoning_effort"] = "none"
        kwargs["enable_thinking"] = False
    elif effective == "on":
        kwargs["enable_thinking"] = True
    elif effective in ("low", "medium", "high", "xhigh"):
        top["reasoning_effort"] = _effort_for_spec(effective, spec)
    return _payload(effective, "lmstudio_reasoning", strip, top=top, kwargs=kwargs)


def _vllm_mlx_wire(cfg, effective: str, spec) -> ThinkingWirePayload:
    strip = ("think", "thinkingConfig", "generationConfig", "thinking_budget",
             "thinking", "preserve_thinking")
    top: dict = {}
    kwargs: dict = {}
    suffix = ""
    model = _model_id(cfg)
    if effective in ("off", "on"):
        kwargs["enable_thinking"] = effective == "on"
        if _wants_prompt_suffix(cfg, spec, model):
            suffix = _suffix_for(cfg, effective)
    elif effective in ("low", "medium", "high", "xhigh"):
        top["reasoning_effort"] = _EFFORT_WIRE.get(effective, "medium")
    return _payload(effective, "chat_template_kwargs", strip,
                    top=top, kwargs=kwargs, suffix=suffix)


# --------------------------------------------------------------------------
# Hosted provider adapters
# --------------------------------------------------------------------------

def _gemini_wire(cfg, effective: str, spec) -> ThinkingWirePayload:
    strip = ("reasoning_effort", "enable_thinking", "chat_template_kwargs",
             "think", "thinking", "thinking_budget", "preserve_thinking")
    model = _model_id(cfg)
    if _is_gemini_modern(model):
        level = {"off": "low", "on": "medium", "low": "low", "medium": "medium",
                 "high": "high", "xhigh": "high"}.get(effective, "medium")
        tc = {"thinkingLevel": level}
        # Gemini 4 needs ``includeThoughts`` to surface thought summaries when
        # thinking is active. The gemini-3 wire contract is pinned to
        # ``thinkingLevel`` alone, so the flag is added for the gemini-4 family.
        if effective != "off" and ("gemini-4" in model or "gemini4" in model):
            tc["includeThoughts"] = True
    else:
        budget = {"off": 0, "on": 8192, "low": 2048, "medium": 8192,
                  "high": 16384, "xhigh": 24576}.get(effective, 0)
        tc = {"thinkingBudget": budget}
        if budget > 0:
            tc["includeThoughts"] = True
    return _payload(effective, "gemini_thinking_config", strip,
                    top={"generationConfig": {"thinkingConfig": tc}})


def _deepseek_wire(cfg, effective: str, spec) -> ThinkingWirePayload:
    strip = _DEEPSEEK_STRIP
    model = _model_id(cfg)
    top: dict = {}
    override = ""
    if effective == "off":
        if model == "deepseek-reasoner":
            override = "deepseek-chat"
        else:
            top["thinking"] = {"type": "disabled"}
    elif effective in ("on", "low", "medium", "high", "xhigh"):
        # A toggle provider has no effort dial: any active level means "on".
        if model == "deepseek-chat":
            override = "deepseek-reasoner"
        else:
            top["thinking"] = {"type": "enabled"}
    return _payload(effective, "deepseek_toggle", strip,
                    top=top, override=override)


def _qwen_wire(cfg, effective: str, spec) -> ThinkingWirePayload:
    strip = _QWEN_STRIP
    top: dict = {}
    if effective == "off":
        top["enable_thinking"] = False
    elif effective == "on":
        top["enable_thinking"] = True
    elif effective in ("low", "medium", "high", "xhigh"):
        top["enable_thinking"] = True
        top["thinking_budget"] = _QWEN_BUDGET[effective]
    return _payload(effective, "dashscope_enable_thinking", strip, top=top)


def _zai_wire(cfg, effective: str, spec) -> ThinkingWirePayload:
    strip = _ZAI_STRIP
    top: dict = {}
    if effective == "off":
        top["thinking"] = {"type": "disabled"}
    elif effective in ("on", "low", "medium", "high", "xhigh"):
        top["thinking"] = {"type": "enabled"}
    return _payload(effective, "zai_thinking", strip, top=top)


def _moonshot_wire(cfg, effective: str, spec) -> ThinkingWirePayload:
    strip = _MOONSHOT_STRIP
    top: dict = {}
    if effective == "off":
        top["thinking"] = {"type": "disabled"}
    elif effective in ("on", "low", "medium", "high", "xhigh"):
        top["thinking"] = {"type": "enabled"}
    return _payload(effective, "moonshot_thinking", strip, top=top)


def _openai_wire(cfg, effective: str, spec,
                 endpoint_kind: str) -> ThinkingWirePayload:
    strip = _OPENAI_STRIP
    if endpoint_kind == "openai_responses":
        top: dict = {}
        if effective in ("low", "medium", "high"):
            top["reasoning"] = {"effort": effective}
        elif effective == "xhigh":
            top["reasoning"] = {"effort": "high"}
        elif effective == "on":
            top["reasoning"] = {"effort": "medium"}
        return _payload(effective, "openai_responses_reasoning", strip, top=top)

    top = {}
    if effective == "off":
        # OpenAI reasoning models accept ``reasoning_effort="none"`` to disable
        # thinking; the spec clamp only yields "off" for models that support it.
        top["reasoning_effort"] = "none"
    elif effective == "on":
        top["reasoning_effort"] = "medium"
    elif effective in ("low", "medium", "high"):
        top["reasoning_effort"] = effective
    elif effective == "xhigh":
        top["reasoning_effort"] = "high"
    return _payload(effective, "reasoning_effort", strip, top=top)


def _anthropic_wire(cfg, effective: str, spec) -> ThinkingWirePayload:
    strip = ("enable_thinking", "chat_template_kwargs", "think",
             "thinking_budget", "thinkingConfig", "generationConfig",
             "reasoning_effort", "reasoning", "preserve_thinking")
    top: dict = {}
    if effective == "off":
        top["thinking"] = {"type": "disabled"}
    elif effective == "on":
        top["thinking"] = {"type": "enabled",
                           "budget_tokens": _ANTHROPIC_BUDGET["medium"]}
    elif effective in ("low", "medium", "high", "xhigh"):
        budget = _ANTHROPIC_BUDGET.get(effective, _ANTHROPIC_BUDGET["high"])
        top["thinking"] = {"type": "enabled", "budget_tokens": budget}
    return _payload(effective, "anthropic_thinking", strip, top=top)


def _is_openrouter_glm(provider_id: str, cfg) -> bool:
    """True only for OpenRouter's z-ai/glm-* model family."""
    if str(provider_id or "").strip().lower() != "openrouter":
        return False
    model = _model_id(cfg)
    return (model.startswith("z-ai/glm")
            or model.startswith("zai/glm"))


def _openrouter_glm_wire(cfg, requested: str, spec) -> ThinkingWirePayload:
    """OpenRouter z-ai/glm-* takes top-level ``reasoning_effort``.

    The family DB catalogues GLM as a binary toggle (off/on), which would
    otherwise clamp every concrete level (low/medium/high) to ``on`` and lose
    the user's requested effort.  This adapter runs on the *requested* level
    before toggle clamping and maps it to OpenRouter's effort spelling.
    """
    if requested == "default" or requested not in _OPENROUTER_GLM_EFFORT:
        return ThinkingWirePayload(
            strip_fields=_ALL_VENDOR_FIELDS, effective_level="default",
            mechanism="none")
    effort = _OPENROUTER_GLM_EFFORT[requested]
    effective = "off" if effort == "none" else effort
    return _payload(
        effective,
        "openrouter_reasoning_effort",
        _OPENROUTER_GLM_STRIP,
        top={"reasoning_effort": effort},
    )


def _generic_wire(cfg, effective: str, spec) -> ThinkingWirePayload:
    strip = ("enable_thinking", "chat_template_kwargs", "think", "thinking",
             "thinking_budget", "thinkingConfig", "generationConfig",
             "preserve_thinking")
    top: dict = {}
    if spec.mode != "none" and effective in ("low", "medium", "high"):
        top["reasoning_effort"] = effective
    elif spec.mode != "none" and effective == "xhigh":
        top["reasoning_effort"] = "high"
    return _payload(effective, "reasoning_effort" if top else "none", strip,
                    top=top)


# --------------------------------------------------------------------------
# Dispatcher + sanitizer
# --------------------------------------------------------------------------

def build_thinking_wire(
    cfg,
    *,
    level: str | None = None,
    disable_thinking: bool | None = None,
    spec: thinking.ThinkingSpec | None = None,
    server_kind: str = "",
    endpoint_kind: str = "openai_chat",
    provider_id: str = "",
) -> ThinkingWirePayload:
    """Build the thinking wire plan for one endpoint.

    ``endpoint_kind`` is one of ``openai_chat``, ``ollama_native``,
    ``openai_responses``, ``gemini_native``, ``anthropic_native``.  ``level``
    is the explicit per-call canonical level (or ``None`` to fall back to the
    config).  ``spec``, ``server_kind`` and ``provider_id`` are resolved from
    ``cfg`` when omitted.
    """
    provider_id, server_kind, spec = _wire_context(
        cfg, spec, server_kind, provider_id)
    requested = resolve_requested_thinking_level(
        cfg, thinking_level=level, disable_thinking=disable_thinking)
    if requested == "default":
        effective = "default"
    else:
        effective = spec.clamp_level(requested)

    # DeepSeek variant routing between the classic ``deepseek-chat`` (non-
    # reasoning) and ``deepseek-reasoner`` (reasoning) models is meaningful
    # even when the configured model has no thinking spec of its own, so it is
    # handled before the ``mode == "none"`` short-circuit below.  User-specified
    # ids such as ``deepseek-v4-pro`` / ``deepseek-flash`` are never rewritten.
    if provider_id == "deepseek" and _model_id(cfg) in (
            "deepseek-chat", "deepseek-reasoner"):
        return _deepseek_wire(cfg, requested, spec)

    # OpenRouter's z-ai/glm-* endpoints expose reasoning_effort even though the
    # family DB describes GLM as a binary toggle.  Handle the requested level
    # before toggle clamping/default short-circuits.
    if _is_openrouter_glm(provider_id, cfg):
        return _openrouter_glm_wire(cfg, requested, spec)

    if effective == "default" or spec.mode == "none":
        return ThinkingWirePayload(
            strip_fields=_ALL_VENDOR_FIELDS, effective_level="default",
            mechanism="none")

    if endpoint_kind == "gemini_native":
        return _gemini_wire(cfg, effective, spec)
    if endpoint_kind == "anthropic_native":
        return _anthropic_wire(cfg, effective, spec)
    if endpoint_kind == "openai_responses":
        return _openai_wire(cfg, effective, spec, endpoint_kind="openai_responses")
    if endpoint_kind == "ollama_native":
        return _ollama_wire(cfg, effective, spec, endpoint_kind="ollama_native")

    # Hosted OpenAI-compatible providers.
    if provider_id == "deepseek":
        return _deepseek_wire(cfg, effective, spec)
    if provider_id == "qwen":
        return _qwen_wire(cfg, effective, spec)
    if provider_id == "zai":
        return _zai_wire(cfg, effective, spec)
    if provider_id == "moonshot":
        return _moonshot_wire(cfg, effective, spec)
    if provider_id == "openai":
        return _openai_wire(cfg, effective, spec, endpoint_kind="openai_chat")

    # Local runtimes.
    if server_kind == "lemonade":
        return _lemonade_wire(cfg, effective, spec)
    if server_kind == "ollama":
        return _ollama_wire(cfg, effective, spec, endpoint_kind=endpoint_kind)
    if server_kind in ("llama-server", "strata", "avalon"):
        return _llamacpp_wire(cfg, effective, spec)
    if server_kind == "lmstudio":
        return _lmstudio_wire(cfg, effective, spec)
    if server_kind in ("vllm", "mlx-lm"):
        return _vllm_mlx_wire(cfg, effective, spec)

    return _generic_wire(cfg, effective, spec)


def build_thinking_wire_for_cfg(
    cfg,
    *,
    level: str | None = None,
    disable_thinking: bool | None = None,
    spec: thinking.ThinkingSpec | None = None,
    server_kind: str = "",
    endpoint_kind: str = "openai_chat",
    provider_id: str = "",
) -> ThinkingWirePayload:
    """Convenience wrapper that resolves ``server_kind``/``provider_id``/``spec``
    from ``cfg`` before dispatching."""
    provider_id, server_kind, spec = _wire_context(
        cfg, spec, server_kind, provider_id)
    return build_thinking_wire(
        cfg, level=level, disable_thinking=disable_thinking, spec=spec,
        server_kind=server_kind, endpoint_kind=endpoint_kind,
        provider_id=provider_id)


def resolve_thinking_summary(
    cfg,
    *,
    level: str | None = None,
) -> dict[str, str]:
    """Resolve ``thinking_level`` / ``thinking_effective`` for a config.

    Never raises: requested falls back to ``"default"`` and effective falls
    back to the requested level if wire construction fails for any reason.
    """
    requested = "default"
    try:
        requested = resolve_requested_thinking_level(
            cfg, thinking_level=level) or "default"
    except Exception:
        requested = "default"
    effective = requested
    wire_effective = ""
    try:
        wire = build_thinking_wire(cfg, level=level)
        wire_effective = str(getattr(wire, "effective_level", "") or "")
        if wire_effective:
            effective = wire_effective
    except Exception:
        effective = requested
    # OpenRouter's z-ai/glm-* family maps concrete effort onto top-level
    # reasoning_effort even though the family DB describes it as a toggle.
    # Report the concrete effort actually sent, never the binary toggle
    # spelling ("on") or a collapsed "medium" for a requested "high".
    try:
        if _is_openrouter_glm(_provider_id(cfg), cfg):
            eff = wire_effective or effective
            if eff and eff != "default":
                effective = eff
                if requested in ("on", "default", ""):
                    requested = eff
                elif requested == "xhigh" and eff == "high":
                    requested = eff
    except Exception:
        pass
    return {
        "thinking_level": str(requested or "default"),
        "thinking_effective": str(effective or requested or "default"),
    }


def strip_unsupported_thinking_fields(
    payload: dict,
    *,
    allowed_keys: set[str] | frozenset[str] | None = None,
    strip_fields: tuple[str, ...] = (),
) -> dict:
    """Return ``payload`` with unsupported thinking fields removed.

    Any vendor thinking field not in ``allowed_keys`` is dropped, then every
    name in ``strip_fields`` is dropped unconditionally.  The input dict is
    never mutated; a sanitized copy is returned so transports can safely call
    this right before dispatch.
    """
    out = dict(payload)
    allowed = set(allowed_keys or ())
    for key in tuple(out):
        if key in _VENDOR_THINKING_FIELDS and key not in allowed:
            out.pop(key, None)
    for key in strip_fields:
        out.pop(key, None)
    return out


__all__ = [
    "ThinkingWirePayload",
    "build_thinking_wire",
    "build_thinking_wire_for_cfg",
    "hosted_provider_strip_fields",
    "resolve_requested_thinking_level",
    "resolve_thinking_summary",
    "strip_unsupported_thinking_fields",
    "thinking_level_is_set",
]
