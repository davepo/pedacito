"""Size-agnostic model tier bands — the single source of truth.

Every place that used to hardcode a ``<=14B`` cutoff, lump a 27B/35B model in
with a 4B or a 70B, or gate tools/atomic-edits on the ``tiny``/``small`` tier
delegates here via :func:`resolve_model_band`. The four open-ended bands are
``<=14b``, ``15b-39b`` (incl. 22B/27B dense and 32B/35B MoE), ``40b+`` (incl.
40B/70B/104B) and ``hosted``. MoE ``total_params_b`` (VRAM / RAM / offload /
training math) is kept separate from ``active_params_b`` (runtime loop
behavior), and empirical model-card calibration plus the effective context
window override pure parameter-count heuristics.
"""

from __future__ import annotations

from dataclasses import dataclass

BANDS = ("<=14b", "15b-39b", "40b+", "hosted")

# Documented hosted EoCC explicit-override maxima (48K ceiling / 36K trigger).
HOSTED_MAX_CEILING_TOKENS = 49_152
HOSTED_MAX_TRIGGER_TOKENS = 36_864

# Built-in Config() placeholder model name (pedacito/config/schema.py).
_DEFAULT_PLACEHOLDER_MODEL = "google/gemma-3-27b"

# band -> (eocc_ceiling, eocc_trigger, mcp_max_active_tools,
#          routing_strictness, atomic_edits_default)
_BAND_DEFAULTS = {
    "<=14b":   (16_384, 12_288, 4, "deterministic", True),
    "15b-39b": (24_576, 18_432, 6, "hybrid",        True),
    "40b+":    (32_768, 24_576, 8, "autonomous",    False),
    "hosted":  (32_768, 24_576, 8, "autonomous",    False),
}


@dataclass(frozen=True)
class ModelBandProfile:
    band: str                      # "<=14b" | "15b-39b" | "40b+" | "hosted"
    legacy_tier: str               # "tiny" | "small" | "medium" | "large" | "local-moe" | "hosted"
    total_params_b: float          # total weights (VRAM / RAM offload math)
    active_params_b: float         # active per-token params (runtime behavior)
    is_moe: bool
    effective_context_tokens: int
    calibration_score: float | None
    eocc_ceiling_tokens: int
    eocc_trigger_tokens: int
    mcp_max_active_tools: int
    atomic_edits_default: bool
    routing_strictness: str
    override_reason: str = ""


def _float(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _float_or_none(value) -> float | None:
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def model_param_counts(cfg) -> tuple[float, float, bool]:
    """``(total_b, active_b, is_moe)`` from the config, else the model id.

    MoE total weights (VRAM/offload/training math) stay separate from the
    active per-token experts (runtime loop behavior). Dense models report
    ``active == total``.
    """
    total = _float(getattr(cfg, "model_params_b", 0))
    active = _float(getattr(cfg, "model_active_params_b", 0))
    arch = str(getattr(cfg, "model_arch", "") or "").strip().lower()
    is_moe = arch in ("moe", "mixture-of-experts")
    if total <= 0 or active <= 0 or not is_moe:
        try:
            from . import profiler
            p_total, p_active, p_moe = profiler._parse_params_from_name(
                str(getattr(cfg, "model", "") or ""))
            if total <= 0:
                total = p_total
            if active <= 0:
                active = p_active
            is_moe = is_moe or p_moe
        except Exception:
            pass
    if not is_moe and active <= 0:
        active = total
    return total, active, is_moe


def _effective_tier(cfg) -> str:
    return str(getattr(cfg, "active_tier", "")
               or getattr(cfg, "tier", "") or "").strip().lower()


def _legacy_tier_from_total(total: float) -> str:
    if total <= 4:
        return "tiny"
    if total <= 10:
        return "small"
    if total <= 32:
        return "medium"
    return "large"


def _band_from_total(total: float) -> str:
    if total <= 14:
        return "<=14b"
    if total <= 39:
        return "15b-39b"
    return "40b+"


def _band_from_legacy(tier: str) -> str:
    if tier in ("tiny", "small"):
        return "<=14b"
    if tier == "medium":
        return "15b-39b"
    if tier in ("large", "local-moe"):
        return "40b+"
    if tier == "hosted":
        return "hosted"
    return "<=14b"


def _is_hosted(cfg) -> bool:
    try:
        from .config import endpoints as _endpoints
        return bool(_endpoints.is_hosted(cfg))
    except Exception:
        return False


def _is_local_moe(cfg) -> bool:
    try:
        from .config import endpoints as _endpoints
        return bool(_endpoints.is_local_moe(cfg))
    except Exception:
        return False


def _calibration_card(cfg, card):
    """Resolve a usable calibration card: explicit arg or ``cfg._card``.

    The on-disk card is deliberately NOT auto-loaded here: band thresholds are
    pure (band + context + explicit overrides), and loading ``model_cards.json``
    on every hot-path resolution would cost disk I/O per gather step. Callers
    that need calibration (``resolve_execution_mode``) load the card themselves
    and pass it in.
    """
    if isinstance(card, dict):
        return card
    if isinstance(getattr(cfg, "_card", None), dict):
        return cfg._card
    return None


def _is_unconfigured_default(cfg) -> bool:
    """True for a bare ``Config()`` that still carries only the default
    placeholder model with no explicit tier, param metadata, or sources."""
    if _effective_tier(cfg):
        return False
    if _float(getattr(cfg, "model_params_b", 0)) > 0:
        return False
    if _float(getattr(cfg, "model_active_params_b", 0)) > 0:
        return False
    if getattr(cfg, "sources", None):
        return False
    model = str(getattr(cfg, "model", "") or "").strip()
    return model in ("", _DEFAULT_PLACEHOLDER_MODEL)


def resolve_model_band(cfg, *, card: dict | None = None) -> ModelBandProfile:
    """Classify any model into an open-ended band and derive its defaults.

    Order: hosted endpoint -> explicit tier -> unconfigured default ->
    MoE/local classification -> parameter band (from total weights) ->
    effective-context scaling -> explicit ceiling/trigger overrides ->
    empirical calibration promotion/tightening.
    """
    hosted = _is_hosted(cfg)
    explicit_tier = _effective_tier(cfg)
    local_moe = (not hosted) and _is_local_moe(cfg)
    total, active, is_moe = model_param_counts(cfg)
    unconfigured = (
        not hosted and not explicit_tier and not local_moe
        and _is_unconfigured_default(cfg)
    )

    if hosted:
        band, legacy = "hosted", "hosted"
    elif explicit_tier:
        legacy = explicit_tier
        band = _band_from_legacy(explicit_tier)
    elif local_moe:
        legacy = "local-moe"
        band = _band_from_total(total) if total > 0 else "40b+"
    elif unconfigured:
        legacy = ""
        band = _band_from_total(total) if total > 0 else "<=14b"
    elif total > 0:
        legacy = _legacy_tier_from_total(total)
        band = _band_from_total(total)
    else:
        legacy = ""
        band = "<=14b"

    ceiling, trigger, mcp, strictness, atomic = _BAND_DEFAULTS[band]
    if unconfigured or (not hosted and not explicit_tier and total <= 0):
        atomic = False
    elif explicit_tier and explicit_tier not in ("tiny", "small", "medium"):
        atomic = False
    nominal_ceiling = ceiling
    ctx = max(1, int(_float(getattr(cfg, "context_tokens", 8192), 8192)))
    reasons: list[str] = []

    # A 40B+ rig with a small configured window gets the tighter ceilings.
    if band == "40b+" and ctx <= 32_768:
        ceiling, trigger = 24_576, 18_432
        reasons.append("context<=32K")

    # Effective-context scaling: when the effective window is smaller than the
    # band's nominal ceiling, scale the ceiling/trigger down proportionally for
    # EVERY band so the trigger never exceeds the ceiling. A 40B+ rig with a
    # window at or just under 32K keeps its 24K/18K special case (ctx is not
    # strictly below the nominal ceiling), while a smaller window scales.
    if ctx < nominal_ceiling:
        ceiling = max(1024, min(ceiling, int(ctx * 0.85)))
        trigger = int(ceiling * 0.75)
        reasons.append(f"context_scale_ctx={ctx}")
    else:
        ceiling = min(ceiling, ctx)

    # Explicit config overrides win over the band defaults, clamped safely
    # below the effective window (and within documented hosted maxima).
    explicit_ceiling = int(_float(getattr(cfg, "eocc_ceiling_tokens", 0)))
    explicit_trigger = int(_float(getattr(cfg, "eocc_trigger_tokens", 0)))
    if explicit_ceiling > 0:
        max_ceiling = min(ctx, HOSTED_MAX_CEILING_TOKENS) if band == "hosted" else ctx
        ceiling = min(explicit_ceiling, max_ceiling)
        reasons.append(f"eocc_ceiling={explicit_ceiling}")
    if explicit_trigger > 0:
        max_trigger = min(ceiling, HOSTED_MAX_TRIGGER_TOKENS) if band == "hosted" else ceiling
        trigger = min(explicit_trigger, max_trigger)
        reasons.append(f"eocc_trigger={explicit_trigger}")
    if trigger > ceiling:
        trigger = ceiling

    # Empirical calibration: promote strictness / tool budget one notch on a
    # strong card, tighten to deterministic on a weak one.
    score: float | None = None
    cal = _calibration_card(cfg, card)
    if isinstance(cal, dict) and not cal.get("_needs_recalibrate"):
        measured = cal.get("measured") or {}
        score = _float_or_none(measured.get("overall"))
        tool_native = _float_or_none(measured.get("tool_choice_native"))
        if score is not None:
            if score >= 0.85 and (tool_native is None or tool_native >= 0.85):
                if strictness == "deterministic":
                    strictness = "hybrid"
                elif strictness == "hybrid":
                    strictness = "autonomous"
                mcp = min(8, mcp + 2)
                reasons.append(f"calibration_score={score:.2f}")
            elif score < 0.55:
                strictness = "deterministic"
                reasons.append(f"calibration_score={score:.2f}")

    return ModelBandProfile(
        band=band,
        legacy_tier=legacy,
        total_params_b=total,
        active_params_b=active,
        is_moe=is_moe,
        effective_context_tokens=ctx,
        calibration_score=score,
        eocc_ceiling_tokens=int(ceiling),
        eocc_trigger_tokens=int(trigger),
        mcp_max_active_tools=int(mcp),
        atomic_edits_default=bool(atomic),
        routing_strictness=strictness,
        override_reason=";".join(reasons),
    )


def eocc_ceiling_trigger(cfg, *, card: dict | None = None) -> tuple[int, int]:
    """``(ceiling, trigger)`` convenience wrapper for EoCC threshold users."""
    band = resolve_model_band(cfg, card=card)
    return band.eocc_ceiling_tokens, band.eocc_trigger_tokens


__all__ = [
    "BANDS",
    "ModelBandProfile",
    "model_param_counts",
    "resolve_model_band",
    "eocc_ceiling_trigger",
]
