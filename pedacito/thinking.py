"""WP-8601: canonical thinking-capability registry and 3-layer resolver.

Pedacito speaks to models that fall into four *thinking* classes, and it must
know which class a configured model belongs to before it can show the right
controls (and send the right wire fields):

    none              no reasoning surface; ``levels == ()``
    toggle            a binary on/off switch (Qwen3, DeepSeek, GLM, Gemma 4, ...)
    always_on_levels  always reasons, no ``off`` (gpt-oss, Inkling) -- effort
                      levels only, ``("low", "medium", "high")``
    levels            full multi-level control from ``off`` through ``high`` /
                      ``xhigh`` (Gemini 2.5+/3/4, OpenAI & Anthropic reasoning)

The module is pure stdlib and imports nothing heavy (and nothing from the rest
of ``pedacito``) at module level, so ``import pedacito`` stays fast and free of
cycles.  All cross-module imports happen lazily inside the resolver.

``resolve_thinking_spec`` walks the layers highest-priority first:

    1. model card            (a *verified* card wins outright; a calibrated
                              card -- valid ``thinking_mode`` plus non-empty
                              ``supported_thinking_levels`` -- is preserved
                              even when ``thinking_verified`` is false, with
                              ``source="card_unverified"``; only a card that
                              recorded ``none`` / empty levels resolves to
                              ``none``)
    2. live server metadata  (Ollama ``/api/show`` ``thinking``, etc.)
    3. family & provider DB  (``arch_defaults.arch_thinking_spec`` then
                              ``providers.provider_thinking_spec``)
    4. conservative fallback (``none`` unless an explicit reasoning signal)

The canonical level vocabulary, legacy spellings (``minimal`` -> ``low``,
``max`` -> ``xhigh``, ``none`` -> ``off``, ``true`` -> ``on``) and the clamping
rules all live here, so the GUI/CLI (WP-8602/8603) can build on one source of
truth.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

# The full canonical level vocabulary. ``"default"`` is a sentinel ("send no
# field / let the model decide"), never a *concrete* selectable level, so it is
# kept out of ``ThinkingSpec.levels``.
CANONICAL_THINKING_LEVELS = ("default", "off", "on", "low", "medium", "high",
                             "xhigh")

# The four model classes this registry distinguishes.
THINKING_MODES = ("none", "toggle", "levels", "always_on_levels")

# Ordered concrete (non-"default") levels, used for clamping and sorting.
_CONCRETE_LEVELS = ("off", "on", "low", "medium", "high", "xhigh")
_LEVEL_INDEX = {level: index for index, level in enumerate(_CONCRETE_LEVELS)}

# Legacy / boolean / enabled spellings folded onto the canonical levels.
_LEVEL_ALIASES = {
    "minimal": "low",
    "max": "xhigh",
    "none": "off",
    "true": "on",
    "false": "off",
    "enabled": "on",
    "disabled": "off",
    "enable": "on",
    "disable": "off",
    "yes": "on",
    "no": "off",
    "0": "off",
    "1": "on",
}


def normalize_level(value: Any) -> str:
    """Fold any requested level spelling onto a canonical level (or ``""``).

    Booleans and numeric 0/1 become ``"on"``/``"off"``; legacy spellings are
    aliased (``minimal`` -> ``low``, ``max`` -> ``xhigh``, ``none`` -> ``off``,
    ``true``/``enabled`` -> ``on``).  Unknown or empty values come back ``""``.
    """
    if value is None:
        return ""
    if isinstance(value, bool):
        return "on" if value else "off"
    text = str(value).strip().lower()
    if not text:
        return ""
    return _LEVEL_ALIASES.get(text, text)


def coerce_thinking_levels(raw: Any) -> tuple[str, ...]:
    """Normalize a level value / iterable into an ordered canonical tuple.

    Drops ``"default"``, empty strings and unknown tokens, deduplicates, and
    sorts by canonical order so ``["high", "off", "low"]`` -> ``("off", "low",
    "high")``.  Used by ``ThinkingSpec`` construction, the model-card reader and
    the server-metadata parser.
    """
    if raw is None:
        return ()
    if isinstance(raw, (str, bool, int)):
        raw = (raw,)
    levels: list[str] = []
    for value in raw:
        level = normalize_level(value)
        if not level or level == "default" or level not in _LEVEL_INDEX:
            continue
        if level not in levels:
            levels.append(level)
    return tuple(sorted(levels, key=_LEVEL_INDEX.get))


def classify_levels(levels: Any) -> tuple[str, tuple[str, ...]]:
    """Infer a ``(mode, levels)`` pair from a concrete level list.

    ``("off", "on")`` -> toggle; any list with ``off`` -> ``levels``; a list
    without ``off`` -> ``always_on_levels``; empty -> ``none``.
    """
    levels = coerce_thinking_levels(levels)
    if not levels:
        return "none", ()
    if levels == ("off", "on"):
        return "toggle", levels
    if "off" in levels:
        return "levels", levels
    return "always_on_levels", levels


def _nearest_level(requested: str, levels: tuple[str, ...]) -> str:
    """The closest supported level to ``requested`` (ties prefer the lower)."""
    if not levels:
        return "on"
    if requested not in _LEVEL_INDEX:
        return levels[0]
    target = _LEVEL_INDEX[requested]
    best = levels[0]
    best_delta: int | None = None
    for level in levels:
        index = _LEVEL_INDEX.get(level)
        if index is None:
            continue
        delta = abs(index - target)
        if best_delta is None or delta < best_delta:
            best_delta = delta
            best = level
    return best


def _concrete_default(default: str, levels: tuple[str, ...]) -> str:
    """A concrete (non-sentinel) default level for a spec, preferring the
    explicitly set default, then ``medium``/``on``, then the lowest level."""
    if default and default in levels:
        return default
    for candidate in ("medium", "on", "high", "low"):
        if candidate in levels:
            return candidate
    return levels[0] if levels else "on"


def _clamp(requested: str, mode: str, levels: tuple[str, ...], default: str,
           max_level: str | None) -> str:
    """The core clamping rule, shared by ``ThinkingSpec.clamp_level``.

    Guarantees: ``none`` yields ``"default"``/``"off"``; ``always_on_levels``
    never yields ``"off"`` (it clamps to the lowest supported level); ``on`` on
    a multi-level spec resolves to the concrete default; any sub-``on`` effort
    level on a ``toggle`` spec collapses to ``"on"``; and ``max_level`` is a
    hard ceiling.
    """
    req = normalize_level(requested)
    if mode == "none" or not levels:
        return "default" if req == "default" else "off"
    if req in ("", "default"):
        return "default"
    if mode == "toggle":
        if req in ("low", "medium", "high", "xhigh"):
            req = "on"
    elif mode in ("levels", "always_on_levels"):
        if req == "on":
            req = _concrete_default(default, levels)
    if mode == "always_on_levels" and req == "off":
        req = levels[0]
    max_norm = normalize_level(max_level) if max_level else ""
    if (max_norm and max_norm in _LEVEL_INDEX and req in _LEVEL_INDEX
            and _LEVEL_INDEX[req] > _LEVEL_INDEX[max_norm]):
        req = max_norm
    if req in levels:
        return req
    return _nearest_level(req, levels)


@dataclass(frozen=True)
class ThinkingSpec:
    """One resolved thinking capability.

    ``levels`` is the ordered canonical list of concrete selectable levels
    (never ``"default"``).  ``default`` is either the sentinel ``"default"`` or
    a concrete level such as ``"on"``/``"medium"``/``"off"``.  ``wire_hint``
    names the request-side mechanism, ``source`` the provenance layer and
    ``verified`` whether a live calibration confirmed it.
    """

    mode: str = "none"
    levels: tuple[str, ...] = ()
    default: str = "none"
    wire_hint: str = "none"
    source: str = "fallback"
    verified: bool = False
    ui_hint: str = ""

    @property
    def supports_thinking(self) -> bool:
        """True when the model has a reasoning surface we can select on."""
        return self.mode != "none" and bool(self.levels)

    @property
    def supports_off(self) -> bool:
        """True when an explicit ``off`` (no thinking) level is available."""
        return "off" in self.levels

    @property
    def concrete_levels(self) -> tuple[str, ...]:
        """The concrete selectable levels, without the ``"default"`` sentinel."""
        return self.levels

    def dropdown_options(self) -> tuple[str, ...]:
        """Ordered UI options: ``()`` for ``none``, else ``("default",) + levels``."""
        if self.mode == "none":
            return ()
        return ("default",) + tuple(self.levels)

    def clamp_level(self, requested: str, *, max_level: str | None = None) -> str:
        """Clamp a requested level into this spec (see :func:`_clamp`)."""
        return _clamp(requested, self.mode, self.levels, self.default, max_level)

    def to_dict(self) -> dict:
        """Serializable form (levels as a list)."""
        return {
            "mode": self.mode,
            "levels": list(self.levels),
            "default": self.default,
            "wire_hint": self.wire_hint,
            "source": self.source,
            "verified": bool(self.verified),
            "ui_hint": self.ui_hint,
        }

    def to_card_fields(self) -> dict:
        """The model-card keys (see ``modelcard`` persistence) for this spec."""
        return {
            "thinking_mode": self.mode,
            "supported_thinking_levels": list(self.levels),
            "thinking_default": self.default,
            "thinking_wire_mechanism": self.wire_hint,
            "thinking_verified": bool(self.verified),
            "thinking_ui_hint": self.ui_hint,
        }

    @classmethod
    def from_dict(cls, data: Any) -> "ThinkingSpec":
        """Rebuild from ``to_dict`` output (unknown/absent fields degrade)."""
        data = data if isinstance(data, dict) else {}
        mode = str(data.get("mode") or "none")
        if mode not in THINKING_MODES:
            mode = "none"
        levels = coerce_thinking_levels(data.get("levels"))
        if mode != "none" and not levels:
            mode = "none"
        return cls(
            mode=mode,
            levels=levels,
            default=_coerce_default(data.get("default"), mode, levels),
            wire_hint=str(data.get("wire_hint") or "none"),
            source=str(data.get("source") or "fallback"),
            verified=bool(data.get("verified")),
            ui_hint=str(data.get("ui_hint") or ""),
        )


def _coerce_default(default: Any, mode: str, levels: tuple[str, ...]) -> str:
    """Validate/repair a default level against ``mode``/``levels``."""
    if mode == "none":
        return "none"
    d = normalize_level(default)
    if d in ("", "default"):
        return "default"
    if d in levels:
        return d
    return _clamp(d, mode, levels, "default", None)


def _build_spec(spec: Any, source: str, verified: bool = False) -> ThinkingSpec:
    """Build a validated ``ThinkingSpec`` from a DB/metadata dict."""
    spec = spec if isinstance(spec, dict) else {}
    mode = str(spec.get("mode") or "none")
    if mode not in THINKING_MODES:
        mode = "none"
    levels = coerce_thinking_levels(spec.get("levels"))
    if mode != "none" and not levels:
        mode = "none"
    return ThinkingSpec(
        mode=mode,
        levels=levels,
        default=_coerce_default(spec.get("default"), mode, levels),
        wire_hint=str(spec.get("wire_hint") or "none"),
        source=source,
        verified=bool(verified),
        ui_hint=str(spec.get("ui_hint") or ""),
    )


def _load_model_card(cfg: Any, base_url: str, model_id: str) -> Any:
    """Best-effort load of the saved card for ``(base_url, model_id)``.

    Prefers ``modelcard.load(cfg)`` when a config is available (so hosted /
    expiry rules apply), else reads the raw store.  Never raises.
    """
    try:
        from . import modelcard
        if cfg is not None and hasattr(modelcard, "load"):
            card = modelcard.load(cfg)
            if isinstance(card, dict):
                return card
        if base_url and model_id and hasattr(modelcard, "_load_all"):
            key = f"{str(base_url).rstrip('/')}|{model_id}"
            card = modelcard._load_all().get(key)
            return card if isinstance(card, dict) else None
    except Exception:
        return None
    return None


def _spec_from_model_card(card: Any) -> ThinkingSpec | None:
    """Layer 3: a *verified* model card's thinking fields, or None."""
    if not isinstance(card, dict) or not bool(card.get("thinking_verified")):
        return None
    mode = str(card.get("thinking_mode") or "").strip()
    if mode not in THINKING_MODES:
        return None
    levels = coerce_thinking_levels(card.get("supported_thinking_levels"))
    if mode != "none" and not levels:
        return None
    return ThinkingSpec(
        mode=mode,
        levels=levels,
        default=_coerce_default(card.get("thinking_default"), mode, levels),
        wire_hint=str(card.get("thinking_wire_mechanism") or "none"),
        source="model_card",
        verified=True,
        ui_hint=str(card.get("thinking_ui_hint") or ""),
    )


# A calibrated card records one of these hint fragments when the live A/B
# probe saw no reasoning output even with thinking enabled: an explicit,
# authoritative *negative* result that Layer 3 name guessing must not override.
_NEGATIVE_PROBE_HINT_MARKERS = (
    "no reasoning observed",
    "not thinking",
    "no thinking",
)


def _is_negative_probe_card(card: Any) -> bool:
    """True when a card records an explicit negative thinking probe result.

    ``probe_thinking_control`` leaves ``thinking_verified=False`` and appends
    "no reasoning observed during probe" to ``thinking_ui_hint`` when the live
    A/B probe saw no reasoning output. That is a live calibration verdict, so
    family/provider name guessing (Layer 3) must not contradict it (F-08).
    """
    if not isinstance(card, dict):
        return False
    if "thinking_verified" not in card:
        return False
    if bool(card.get("thinking_verified")):
        return False
    hint = str(card.get("thinking_ui_hint") or "").lower()
    return any(marker in hint for marker in _NEGATIVE_PROBE_HINT_MARKERS)


def _spec_from_unverified_card(card: Any) -> ThinkingSpec | None:
    """Layer 1b: a calibrated card whose live probe could not confirm reasoning.

    ``probe_thinking_control`` records ``thinking_verified=False`` and appends
    "no reasoning observed during probe" when the live A/B probe saw no
    separate reasoning channel. That card is still *calibrated*: it carries the
    ``thinking_mode`` / ``supported_thinking_levels`` the resolver chose, and a
    server that answers reasoning in-band (Lemonade) simply does not emit a
    separate ``reasoning_content`` block. So preserve the card's recorded mode,
    levels, wire mechanism and hint (``source="card_unverified"``,
    ``verified=False``) instead of collapsing them to ``none`` -- which would
    hide the thinking dropdown and ``/think`` for Qwen3.5-family models.

    Only collapse to ``none`` when the card itself recorded ``thinking_mode``
    ``"none"`` (or empty ``supported_thinking_levels``).
    """
    if not _is_negative_probe_card(card):
        return None
    mode = str(card.get("thinking_mode") or "").strip()
    levels = coerce_thinking_levels(card.get("supported_thinking_levels"))
    if mode in THINKING_MODES and mode != "none" and levels:
        return ThinkingSpec(
            mode=mode,
            levels=levels,
            default=_coerce_default(card.get("thinking_default"), mode, levels),
            wire_hint=str(card.get("thinking_wire_mechanism") or "none"),
            source="card_unverified",
            verified=False,
            ui_hint=str(card.get("thinking_ui_hint") or "").strip(),
        )
    return ThinkingSpec(
        mode="none",
        levels=(),
        default="none",
        wire_hint="none",
        source="card_unverified",
        verified=False,
        ui_hint=str(card.get("thinking_ui_hint") or "").strip(),
    )


def _spec_from_server_metadata(meta: Any) -> ThinkingSpec | None:
    """Layer 2: live server metadata (raw Ollama payload or pre-normalized)."""
    if not isinstance(meta, dict) or not meta:
        return None
    if "mode" not in meta:
        # A raw Ollama ``/api/show`` (or similar) payload: normalize it first.
        try:
            from . import servers
            meta = servers.parse_ollama_show_thinking(meta)
        except Exception:
            return None
        if not meta:
            return None
    if str(meta.get("mode") or "") not in THINKING_MODES:
        return None
    return _build_spec(meta, source="server_metadata")


# Qwen3.5-family models rebranded without the "qwen" stem (Lemonade's Qwopus
# line, e.g. ``Qwopus3.5-9B-Coder`` / ``Qwopus3-8B``). ``ARCH_LIBRARY`` only
# knows the "qwen3.5" / "qwen4" spellings, so Layer 3 must match this alias
# too, or Qwopus cards fall through to ``none`` before calibration.
_QWEN35_FAMILY_ALIAS = "qwopus"


def _is_qwen35_family_alias(model_id: str) -> bool:
    name = str(model_id or "").lower().replace("_", ".").replace("-", ".")
    return bool(name) and _QWEN35_FAMILY_ALIAS in name


def _spec_from_family_and_provider(model_id: str, base_url: str, provider: str,
                                   arch_info: Any,
                                   family_spec: Any = None) -> ThinkingSpec | None:
    """Layer 1: a specific local family spec first, then a hosted provider spec."""
    if family_spec and str(family_spec.get("mode") or "") in THINKING_MODES:
        return _build_spec(family_spec, source="family_db")
    if model_id:
        if _is_qwen35_family_alias(model_id):
            return _build_spec(
                {"mode": "toggle", "levels": ("off", "on"), "default": "on",
                 "wire_hint": "chat_template_kwargs"},
                source="family_db")
        try:
            from . import arch_defaults
            spec = arch_defaults.arch_thinking_spec(model_id, info=arch_info)
        except Exception:
            spec = None
        if spec and str(spec.get("mode") or "") in THINKING_MODES:
            return _build_spec(spec, source="family_db")
    try:
        from . import providers
        pspec = providers.provider_thinking_spec(provider or base_url, model_id)
    except Exception:
        pspec = None
    if pspec and str(pspec.get("mode") or "") in THINKING_MODES:
        return _build_spec(pspec, source="provider_db")
    return None


_REASONING_MARKERS = ("thinking", "reasoner", "reasoning", "qwq", "think")


def _has_reasoning_signal(model_id: str) -> bool:
    """An explicit name-level signal that an unknown model reasons."""
    name = str(model_id or "").lower().replace("_", ".").replace("-", ".")
    if not name:
        return False
    if any(marker in name for marker in _REASONING_MARKERS):
        return True
    return "r1" in name.split(".")


def _fallback_spec(model_id: str) -> ThinkingSpec:
    """Conservative fallback: ``none`` unless an explicit reasoning signal."""
    if _has_reasoning_signal(model_id):
        return ThinkingSpec(mode="toggle", levels=("off", "on"), default="on",
                            wire_hint="chat_template_kwargs", source="fallback")
    return ThinkingSpec(mode="none", levels=(), default="none",
                        wire_hint="none", source="fallback")


def resolve_thinking_spec(model_id: str = "", *, base_url: str = "",
                          provider: str = "", server_kind: str = "",
                          server_metadata: dict | None = None,
                          model_card: Any = None, cfg: Any = None,
                          arch_info: dict | None = None,
                          family_spec: dict | None = None,
                          fetch_server_metadata: bool = False) -> ThinkingSpec:
    """Resolve a model's thinking capability, highest-priority layer first.

    1. model card: a *verified* card wins outright (Layer 1); a calibrated
       card with a valid ``thinking_mode`` and ``supported_thinking_levels``
       is preserved even when ``thinking_verified=False`` (e.g. "no reasoning
       observed during probe"), with ``source="card_unverified"`` -- a probe
       that saw no separate reasoning channel does not undo the recorded
       toggle/levels control. Only a card that recorded ``none`` / empty
       levels resolves to ``none``;
    2. live server metadata (``server_metadata``, optionally fetched when
       ``fetch_server_metadata`` and ``(base_url, model_id, server_kind)`` are
       all provided -- never on by default so callers stay offline-safe);
    3. family & provider DB (an explicit ``family_spec``, then
       ``arch_defaults.arch_thinking_spec``, then
       ``providers.provider_thinking_spec``);
    4. conservative fallback (``none`` unless a reasoning signal is explicit).

    Never raises and never blocks: every sub-layer is best-effort.
    """
    card = model_card if isinstance(model_card, dict) else None
    if card is None and cfg is not None:
        card = _load_model_card(cfg, base_url, model_id)
    spec = _spec_from_model_card(card)
    if spec is not None:
        return spec
    unverified_spec = _spec_from_unverified_card(card)
    if unverified_spec is not None:
        # When an old unverified card recorded a coarse toggle ("off"/"on")
        # before the family DB or live probe knew multi-level effort support
        # (e.g. Qwen4 / Qwen3.8), let a richer multi-level family/provider
        # spec upgrade it so the GUI exposes all real thinking levels.
        if unverified_spec.mode == "toggle":
            richer = _spec_from_family_and_provider(
                model_id, base_url, provider, arch_info,
                family_spec=family_spec)
            if richer is not None and richer.mode in ("levels", "always_on_levels"):
                return richer
        return unverified_spec

    meta = server_metadata
    if meta is None and fetch_server_metadata and base_url and model_id \
            and server_kind:
        try:
            from . import servers
            meta = servers.probe_model_thinking_metadata(
                base_url, model_id, server_kind=server_kind)
        except Exception:
            meta = None
    spec = _spec_from_server_metadata(meta)
    if spec is not None:
        return spec

    spec = _spec_from_family_and_provider(model_id, base_url, provider,
                                          arch_info, family_spec)
    if spec is not None:
        return spec

    return _fallback_spec(model_id)


# --------------------------------------------------------------------------
# Inline `profile:level` / `model:level` parsing (WP-8603a)
# --------------------------------------------------------------------------

_INLINE_THINKING_TOKENS = frozenset({
    "default", "off", "on", "low", "medium", "high", "xhigh",
    "minimal", "max", "none",
})


def parse_inline_thinking(spec: str) -> tuple[str, str]:
    """Split a recognized trailing ``:level`` suffix from a profile or model id.

    Preserves URLs (``://``) and Ollama/container tags such as ``qwen3:32b``,
    ``llama3:latest``, ``Qwen4-35B:latest``, and ``deepseek-r1:14b-q4``
    because only recognized canonical/legacy thinking tokens are split after
    the last ``:``.  Returns ``(clean_name, canonical_level)``, with
    ``canonical_level == ""`` when no recognized level suffix is present.
    """
    value = str(spec or "").strip()
    if not value or "://" in value:
        return value, ""
    base, sep, suffix = value.rpartition(":")
    if not sep or not base:
        return value, ""
    low = suffix.strip().lower()
    if low not in _INLINE_THINKING_TOKENS:
        return value, ""
    return base, normalize_level(low)


# --------------------------------------------------------------------------
# Natural-language user thinking directives & orchestrator policy (WP-8603a)
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class ThinkingDirective:
    """Structured thinking policy parsed from natural-language directives."""

    default_level: str = ""
    routine_level: str = ""
    review_level: str = ""
    security_level: str = ""
    architecture_level: str = ""
    raw_directive: str = ""
    source: str = ""

    @property
    def has_overrides(self) -> bool:
        return bool(
            self.default_level or self.routine_level or self.review_level
            or self.security_level or self.architecture_level
        )

    def level_for_category(self, category: str) -> str:
        cat = str(category or "").strip().lower()
        if cat == "security" and self.security_level:
            return self.security_level
        if cat == "architecture" and self.architecture_level:
            return self.architecture_level
        if cat == "review" and self.review_level:
            return self.review_level
        if cat == "routine" and self.routine_level:
            return self.routine_level
        return self.default_level

    def to_dict(self) -> dict[str, Any]:
        return {
            "default_level": self.default_level,
            "routine_level": self.routine_level,
            "review_level": self.review_level,
            "security_level": self.security_level,
            "architecture_level": self.architecture_level,
            "raw_directive": self.raw_directive,
            "source": self.source,
        }

    @classmethod
    def from_dict(cls, data: Any) -> "ThinkingDirective":
        if not isinstance(data, dict):
            return cls()

        def _norm(key: str) -> str:
            val = normalize_level(data.get(key))
            return val if val in CANONICAL_THINKING_LEVELS else ""

        return cls(
            default_level=_norm("default_level"),
            routine_level=_norm("routine_level"),
            review_level=_norm("review_level"),
            security_level=_norm("security_level"),
            architecture_level=_norm("architecture_level"),
            raw_directive=str(data.get("raw_directive") or ""),
            source=str(data.get("source") or ""),
        )


ThinkingPolicy = ThinkingDirective


@dataclass(frozen=True)
class ThinkingDecision:
    """Resolved orchestrator thinking-level decision with clamping provenance."""

    requested_level: str
    effective_level: str
    max_thinking_level: str
    clamped: bool
    overridden: bool
    allow_override: bool
    category: str
    reason: str
    source: str
    directive: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "requested_level": self.requested_level,
            "effective_level": self.effective_level,
            "max_thinking_level": self.max_thinking_level,
            "clamped": bool(self.clamped),
            "overridden": bool(self.overridden),
            "allow_override": bool(self.allow_override),
            "category": self.category,
            "reason": self.reason,
            "source": self.source,
            "directive": self.directive,
        }


_THINKING_ANCHOR_RE = re.compile(
    r"(?<!\w)(?:thinking|think|pensamiento|razonamiento|pensar|piensa)(?![\w-])",
    re.IGNORECASE,
)

_CLAUSE_SPLIT_RE = re.compile(
    r"\s*(?:[;.\n]+|,\s*|\b(?:and|while|whereas|but|y|mientras|pero)\b)\s*",
    re.IGNORECASE,
)

_CLAUSE_OFF_RE = re.compile(
    r"(?<!\w)(?:turn\s+off\s+thinking|disable\s+thinking|no\s+thinking|"
    r"without\s+thinking|thinking\s*(?:=|:)?\s*off|"
    r"sin\s+(?:pensamiento|razonamiento|pensar)|"
    r"(?:apaga(?:r)?|desactiva(?:r)?)\s+(?:el\s+)?(?:pensamiento|razonamiento))(?![\w-])",
    re.IGNORECASE,
)
_CLAUSE_ON_RE = re.compile(
    r"(?<!\w)(?:turn\s+on\s+thinking|enable\s+thinking|with\s+thinking|"
    r"thinking\s*(?:=|:)?\s*on|"
    r"(?:activa(?:r)?)\s+(?:el\s+)?(?:pensamiento|razonamiento)|"
    r"con\s+(?:pensamiento|razonamiento))(?![\w-])",
    re.IGNORECASE,
)
_CLAUSE_THINK_HARD_RE = re.compile(
    r"(?<!\w)(?:think\s+(?:harder|deeply|max|maximum)|"
    r"piensa\s+(?:profundo|duro|m[aá]ximo)|"
    r"think\s+hard)(?![\w-])",
    re.IGNORECASE,
)

# Order matters: check xhigh before high, medium before everything generic.
_LEVEL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("xhigh", re.compile(
        r"(?<!\w)(?:x-?high|extra[- ]high|max(?:imum)?|ultra|"
        r"muy\s+alt[oa]|m[aá]xim[oa]|extra\s+alt[oa])(?![\w-])",
        re.IGNORECASE)),
    ("high", re.compile(
        r"(?<!\w)(?:high|deep|thorough|careful|hard|"
        r"alt[oa]|profund[oa]|duro|fuerte)(?![\w-])",
        re.IGNORECASE)),
    ("medium", re.compile(
        r"(?<!\w)(?:medium|moderate|balanced|"
        r"medi[oa]|moderad[oa]|equilibrad[oa])(?![\w-])",
        re.IGNORECASE)),
    ("low", re.compile(
        r"(?<!\w)(?:low|minimal|light|"
        r"baj[oa]|m[ií]nim[oa]|liger[oa])(?![\w-])",
        re.IGNORECASE)),
    ("off", re.compile(
        r"(?<!\w)(?:off|disabled?|none|apagad[oa]|desactivad[oa])(?![\w-])",
        re.IGNORECASE)),
    ("on", re.compile(
        r"(?<!\w)(?:on|enabled?|activad[oa])(?![\w-])",
        re.IGNORECASE)),
    ("default", re.compile(
        r"(?<!\w)(?:default|por\s+defecto|predeterminad[oa])(?![\w-])",
        re.IGNORECASE)),
)

_SCOPE_SECURITY_RE = re.compile(
    r"(?<!\w)(?:security|auth(?:entication)?|crypto|secrets?|tokens?|"
    r"vulnerabilit(?:y|ies)|hardening|ssrf|xss|csrf|audit|"
    r"seguridad|autenticaci[oó]n|vulnerabilidad(?:es)?|auditor[ií]a)(?![\w-])",
    re.IGNORECASE,
)
_SCOPE_ARCH_RE = re.compile(
    r"(?<!\w)(?:architect(?:ure|ural)?|design|refactor(?:ing)?|migrat(?:e|ion)|"
    r"schema|subsystem|pipeline|worker_systems|"
    r"arquitectura|dise[ñn]o|refactorizaci[oó]n|migraci[oó]n)(?![\w-])",
    re.IGNORECASE,
)
_SCOPE_REVIEW_RE = re.compile(
    r"(?<!\w)(?:reviews?|verif(?:y|ication)|gates?|qa|"
    r"revisi[oó]n(?:es)?|verificaci[oó]n|evaluaci[oó]n)(?![\w-])",
    re.IGNORECASE,
)
_SCOPE_ROUTINE_RE = re.compile(
    r"(?<!\w)(?:routine|simple|trivial|quick|fast|minor|boilerplate|docs?|"
    r"worker_fast|quick\s+edits?|"
    r"rutinari[oa]s?|sencill[oa]s?|r[aá]pid[oa]s?|simples?|menor(?:es)?|"
    r"trivial(?:es)?|tareas?\s+rutinarias?|ediciones?\s+r[aá]pidas?|"
    r"cambios?\s+r[aá]pidos?)(?![\w-])",
    re.IGNORECASE,
)


def _extract_clause_level(clause: str, *, allow_bare: bool) -> str:
    """Extract a canonical thinking level from one clause."""
    if _CLAUSE_OFF_RE.search(clause):
        return "off"
    if _CLAUSE_THINK_HARD_RE.search(clause):
        low_c = clause.lower()
        return "xhigh" if ("harder" in low_c or "max" in low_c or "máx" in low_c) else "high"
    has_anchor = bool(_THINKING_ANCHOR_RE.search(clause))
    if not has_anchor and not allow_bare:
        return ""
    if _CLAUSE_ON_RE.search(clause):
        # Only treat as "on" if no finer level (low/medium/high/xhigh) is present.
        for lvl, pat in _LEVEL_PATTERNS[:4]:
            if pat.search(clause):
                return lvl
        return "on"
    for lvl, pat in _LEVEL_PATTERNS:
        if pat.search(clause):
            return lvl
    return ""


def parse_thinking_directive(text: str) -> ThinkingDirective:
    """Deterministically parse EN/ES natural-language thinking directives.

    Examples::

        "use low thinking for routine WPs and high thinking for security review"
        "turn off thinking for quick edits, use xhigh for architecture review"
        "usa pensamiento bajo para tareas rutinarias y alto para revisión de seguridad"
        "no thinking" / "sin pensamiento" / "think hard"
    """
    raw = " ".join(str(text or "").split())
    if not raw or not _THINKING_ANCHOR_RE.search(raw):
        return ThinkingDirective()

    clauses = [c.strip() for c in _CLAUSE_SPLIT_RE.split(raw) if c and c.strip()]
    if not clauses:
        clauses = [raw]

    has_global_anchor = any(_THINKING_ANCHOR_RE.search(c) for c in clauses)
    multi_clause = len(clauses) > 1
    default_level = ""
    routine_level = ""
    review_level = ""
    security_level = ""
    architecture_level = ""
    matched_clauses: list[str] = []

    for idx, clause in enumerate(clauses):
        # In multi-clause directives ("use low thinking for X and high for Y"),
        # a later clause may omit repeating "thinking" if an earlier clause set
        # the thinking context.
        allow_bare = bool(multi_clause and idx > 0 and has_global_anchor
                          and (_SCOPE_SECURITY_RE.search(clause)
                               or _SCOPE_ARCH_RE.search(clause)
                               or _SCOPE_REVIEW_RE.search(clause)
                               or _SCOPE_ROUTINE_RE.search(clause)))
        level = _extract_clause_level(clause, allow_bare=allow_bare)
        if not level:
            continue
        matched_clauses.append(clause)
        is_sec = bool(_SCOPE_SECURITY_RE.search(clause))
        is_arch = bool(_SCOPE_ARCH_RE.search(clause))
        is_rev = bool(_SCOPE_REVIEW_RE.search(clause))
        is_rout = bool(_SCOPE_ROUTINE_RE.search(clause))
        if not (is_sec or is_arch or is_rev or is_rout):
            default_level = level
            continue
        if is_sec:
            security_level = level
        if is_arch:
            architecture_level = level
        if is_rout:
            routine_level = level
        if is_rev and not (is_sec or is_arch):
            review_level = level

    if not (default_level or routine_level or review_level
            or security_level or architecture_level):
        return ThinkingDirective()

    return ThinkingDirective(
        default_level=default_level,
        routine_level=routine_level,
        review_level=review_level,
        security_level=security_level,
        architecture_level=architecture_level,
        raw_directive="; ".join(matched_clauses)[:240],
        source="user_directive",
    )


def classify_thinking_category(task_text: str, *, profile_tier: str = "",
                               route: str = "") -> str:
    """Classify a task or work package into ``security``, ``architecture``,
    ``review``, ``routine``, or ``""``."""
    text = str(task_text or "").strip()
    if _SCOPE_SECURITY_RE.search(text):
        return "security"
    if _SCOPE_ARCH_RE.search(text) or str(profile_tier or "").strip().lower() == "worker_systems":
        return "architecture"
    if _SCOPE_REVIEW_RE.search(text):
        return "review"
    if _SCOPE_ROUTINE_RE.search(text) or str(profile_tier or "").strip().lower() == "worker_fast":
        return "routine"
    if str(route or "").strip().lower() == "ask":
        return "routine"
    if str(route or "").strip().lower() == "plan":
        return "architecture"
    return ""


def _spec_supports_xhigh(cfg: Any) -> bool:
    """Best-effort: does the model's resolved ThinkingSpec advertise ``xhigh``?

    Used only when BOTH ceiling knobs are untouched defaults (B-37 / H5-24):
    a model whose verified card / provider spec genuinely supports ``xhigh``
    must not be clamped to ``high`` by the global default caps. Never raises
    and never fetches server metadata (offline-safe)."""
    try:
        model_id = str(getattr(cfg, "model", "") or "")
        clean_model, _ = parse_inline_thinking(model_id)
        spec = resolve_thinking_spec(
            clean_model or model_id,
            base_url=str(getattr(cfg, "base_url", "") or ""),
            provider=str(getattr(cfg, "provider", "") or ""),
            server_kind=str(getattr(cfg, "server_kind", "") or ""),
            cfg=cfg,
        )
        return "xhigh" in tuple(getattr(spec, "levels", ()) or ())
    except Exception:
        return False


def max_thinking_ceiling(cfg: Any) -> str:
    """The effective maximum concrete thinking level configured on ``cfg``.

    Honors ``cfg.sources`` when present so an explicit ``max_thinking_level``
    can raise the ceiling (e.g. ``"xhigh"``) over an untouched default
    ``max_effort_level = "high"``, while taking the strictest of both when
    both are explicitly configured (or on plain ``SimpleNamespace`` objects).
    When BOTH knobs are untouched defaults, the ceiling follows the model's
    resolved capability: a spec advertising ``xhigh`` lifts the default caps
    (B-37 / H5-24); explicit pins are always enforced strictly.
    """
    if cfg is None:
        return ""
    raw_mt = normalize_level(getattr(cfg, "max_thinking_level", ""))
    raw_me = normalize_level(getattr(cfg, "max_effort_level", ""))
    mt = raw_mt if raw_mt in _LEVEL_INDEX else ""
    me = raw_me if raw_me in _LEVEL_INDEX else ""

    sources = getattr(cfg, "sources", None)
    if isinstance(sources, dict) and (
            "max_thinking_level" in sources or "max_effort_level" in sources):
        mt_explicit = sources.get("max_thinking_level", "default") != "default"
        me_explicit = sources.get("max_effort_level", "default") != "default"
        if mt_explicit and not me_explicit and mt:
            return mt
        if me_explicit and not mt_explicit and me:
            return me
        if not mt_explicit and not me_explicit and _spec_supports_xhigh(cfg):
            # B-37 / H5-24: untouched default caps must not clamp away a
            # level the model genuinely supports (verified card / provider
            # spec lists xhigh). Any explicit pin above still wins strictly.
            return "xhigh"
    elif type(cfg).__name__ == "Config":
        # Direct Config(...) construction leaves sources={}: allow an explicit
        # non-default value on either knob to raise over the other's default.
        if mt == "xhigh" and me == "high":
            return "xhigh"
        if me == "xhigh" and mt == "high":
            return "xhigh"

    ceilings = [c for c in (mt, me) if c]
    if not ceilings:
        return ""
    return min(ceilings, key=_LEVEL_INDEX.get)


def _static_cfg_thinking_level(cfg: Any) -> str:
    """Resolve the user's static configured thinking level without overrides."""
    if cfg is None:
        return "default"
    tl = normalize_level(getattr(cfg, "thinking_level", "default"))
    if tl in _LEVEL_INDEX:
        return tl
    if bool(getattr(cfg, "disable_thinking", False)):
        return "off"
    re_val = normalize_level(getattr(cfg, "reasoning_effort", "default"))
    if re_val in _LEVEL_INDEX:
        return re_val
    return "default"


def resolve_orchestrator_thinking(
    cfg: Any,
    task_text: str = "",
    *,
    category: str = "",
    directive: ThinkingDirective | None = None,
    spec: ThinkingSpec | None = None,
    route: str = "",
    profile_tier: str = "",
    complexity: str = "",
    explicit_level: str = "",
) -> ThinkingDecision:
    """Resolve an orchestrator/router thinking decision with strict clamping.

    * When ``cfg.allow_orchestrator_thinking_override`` is ``False``, honors
      the user's static ``cfg.thinking_level`` (or legacy equivalent) without
      applying any directive or complexity override.
    * When ``True``, applies any matching user directive first, else falls back
      to task/route complexity policy, then strictly clamps to
      ``max_thinking_level`` and ``spec`` via ``ThinkingSpec.clamp_level``.
    """
    allow_override = (
        True if cfg is None
        else bool(getattr(cfg, "allow_orchestrator_thinking_override", True))
    )
    max_cap = max_thinking_ceiling(cfg) or "high"
    static_level = _static_cfg_thinking_level(cfg)
    resolved_cat = str(category or "").strip().lower() or classify_thinking_category(
        task_text, profile_tier=profile_tier, route=route)

    if not allow_override:
        effective = static_level
        clamped = False
        if (effective in _LEVEL_INDEX and max_cap in _LEVEL_INDEX
                and _LEVEL_INDEX[effective] > _LEVEL_INDEX[max_cap]):
            effective = max_cap
            clamped = True
        return ThinkingDecision(
            requested_level=static_level,
            effective_level=effective,
            max_thinking_level=max_cap,
            clamped=clamped,
            overridden=False,
            allow_override=False,
            category=resolved_cat,
            reason="orchestrator thinking override disabled; kept static thinking_level",
            source="config_static",
            directive=directive.raw_directive if directive else "",
        )

    parsed_dir = directive if directive is not None else parse_thinking_directive(task_text)
    requested = ""
    source = "config"
    reason = "kept configured thinking_level"

    exp = normalize_level(explicit_level)
    if exp in CANONICAL_THINKING_LEVELS and exp != "":
        requested = exp
        source = "explicit_wp"
        reason = f"explicit work-package thinking_level={exp}"
    elif parsed_dir and parsed_dir.has_overrides:
        dir_level = parsed_dir.level_for_category(resolved_cat)
        if dir_level:
            requested = dir_level
            source = "user_directive"
            reason = (
                f"user directive set {dir_level} for {resolved_cat or 'task'}"
            )

    if not requested:
        comp = str(complexity or "").strip().lower()
        if resolved_cat in ("security", "architecture"):
            requested = "high"
            source = "orchestrator_policy"
            reason = f"{resolved_cat} task recommends high thinking"
        elif resolved_cat == "review" or str(route or "").lower() == "plan" or comp == "complex":
            requested = "medium"
            source = "orchestrator_policy"
            reason = f"{resolved_cat or route or comp} task recommends medium thinking"
        elif resolved_cat == "routine" or comp == "routine":
            requested = "low"
            source = "orchestrator_policy"
            reason = f"{resolved_cat or 'routine'} task recommends low thinking"
        else:
            requested = static_level
            source = "config"
            reason = "default config thinking_level"

    if requested == "default":
        effective = "default"
    elif spec is not None:
        effective = spec.clamp_level(requested, max_level=max_cap)
    else:
        effective = requested
        if (effective in _LEVEL_INDEX and max_cap in _LEVEL_INDEX
                and _LEVEL_INDEX[effective] > _LEVEL_INDEX[max_cap]):
            effective = max_cap

    clamped = (requested != "default" and effective != requested)
    if clamped:
        reason = f"{reason} (clamped {requested} -> {effective})"

    overridden = (effective != static_level)
    return ThinkingDecision(
        requested_level=requested,
        effective_level=effective,
        max_thinking_level=max_cap,
        clamped=clamped,
        overridden=overridden,
        allow_override=True,
        category=resolved_cat,
        reason=reason,
        source=source,
        directive=parsed_dir.raw_directive if parsed_dir else "",
    )


__all__ = [
    "CANONICAL_THINKING_LEVELS",
    "THINKING_MODES",
    "ThinkingDecision",
    "ThinkingDirective",
    "ThinkingPolicy",
    "ThinkingSpec",
    "classify_levels",
    "classify_thinking_category",
    "coerce_thinking_levels",
    "max_thinking_ceiling",
    "normalize_level",
    "parse_inline_thinking",
    "parse_thinking_directive",
    "resolve_orchestrator_thinking",
    "resolve_thinking_spec",
]
