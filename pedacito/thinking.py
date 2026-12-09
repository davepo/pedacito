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

``resolve_thinking_spec`` walks the three layers highest-priority first:

    1. verified model card   (``thinking_verified`` + valid levels on the card)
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


def _spec_from_family_and_provider(model_id: str, base_url: str, provider: str,
                                   arch_info: Any,
                                   family_spec: Any = None) -> ThinkingSpec | None:
    """Layer 1: a specific local family spec first, then a hosted provider spec."""
    if family_spec and str(family_spec.get("mode") or "") in THINKING_MODES:
        return _build_spec(family_spec, source="family_db")
    if model_id:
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

    1. verified model card (``model_card``, or loaded from the saved card for
       ``(base_url, model_id)`` / ``cfg``);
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


__all__ = [
    "CANONICAL_THINKING_LEVELS",
    "THINKING_MODES",
    "ThinkingSpec",
    "classify_levels",
    "coerce_thinking_levels",
    "normalize_level",
    "resolve_thinking_spec",
]
