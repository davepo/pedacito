"""Cache-first hosted cost routing (WP-8006).

The module is deliberately import-light: the registry and config helpers are
imported inside functions, so ``import pedacito`` never pays for pricing or
provider metadata until a hosted request actually asks for a route.

Every decision is additive and safe by default. Local servers are never
throttled, a flat-rate plan is never downgraded, and the active session model
is only switched after reasoning effort has already been stepped down (a model
switch would throw away a 90-95% warm prompt-prefix cache).
"""

from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping, Sequence

# DeepSeek's published peak windows (Mon-Fri, UTC): 01:00-04:00 and
# 06:00-10:00. Everything outside them, plus weekends and listed holidays, is
# off-peak and 50% cheaper.
_DEEPSEEK_PEAK_WINDOWS = ((1, 4), (6, 10))

# The public reasoning-effort ladder, cheapest last. "default" is a real
# config value but not a ladder rung: the router treats it as "high".
_EFFORT_LADDER = ("max", "high", "medium", "low", "minimal")
_DEFAULT_EFFORT_RUNG = "high"

# Roles that always run on the cheap subagent model when one is configured.
_CHEAP_ROLES = ("subagent", "scout")

# Roles whose work is latency tolerant, so flex/batch tiers are acceptable.
_LATENCY_TOLERANT_ROLES = ("eval", "audit")


@dataclass(frozen=True)
class CacheTTLStatus:
    """Live warm/cold view of a provider's prompt-prefix cache."""

    state: str                     # "warm" | "expiring" | "cold" | "local"
    remaining_s: float
    ttl_s: int
    provider_id: str
    last_hit_at: float


@dataclass(frozen=True)
class CostRoutingDecision:
    """One cache-first routing decision, safe to log (no prompts/secrets)."""

    selected_model: str
    selected_effort: str
    service_tier: str
    disable_thinking: bool | None
    use_explicit_cache: bool
    cache_ttl: str
    off_peak_active: bool
    flat_rate_plan: bool
    context_cliff_warning: str
    reason: str
    # --- advisory specialty/complexity telemetry (WP-8302) -----------------
    # Optional and backwards-compatible: callers that do not pass them keep the
    # heuristic defaults, so every existing caller/test is unchanged. These are
    # populated from an optional semantic-router recommendation and displayed by
    # WP-8303; they never change the cost decision itself.
    specialty: str = ""
    complexity: str = ""
    router_backend: str = "heuristic"
    router_confidence: float = 1.0
    router_latency_ms: float = 0.0
    router_fallback_reason: str = ""
    # --- WP-9618 model policy resolution (empty when no policy configured) ---
    policy_mode: str = ""
    policy_reasons: tuple[str, ...] = ()
    policy_route: str = ""
    policy_explanation: str = ""
    policy_uncertainty: tuple[str, ...] = ()
    optimization_hints: tuple[str, ...] = ()
    rate_limit_rpm: float | None = None
    rate_limit_tpm: float | None = None
    capability_fields: tuple[str, ...] = ()
    capability_stale: tuple[str, ...] = ()


def _as_utc(now_utc: datetime | None) -> datetime:
    """Normalise an optional datetime to an aware UTC value."""
    if now_utc is None:
        return datetime.now(timezone.utc)
    if now_utc.tzinfo is None:
        return now_utc.replace(tzinfo=timezone.utc)
    return now_utc.astimezone(timezone.utc)


def is_deepseek_off_peak(now_utc: datetime | None = None,
                         holidays_utc: set[str] | None = None) -> bool:
    """True on Sat/Sun, listed UTC holidays, or Mon-Fri outside the peak
    windows 01:00-04:00 and 06:00-10:00 UTC."""
    now = _as_utc(now_utc)
    if now.weekday() >= 5:
        return True
    if holidays_utc and now.date().isoformat() in holidays_utc:
        return True
    for start, end in _DEEPSEEK_PEAK_WINDOWS:
        if start <= now.hour < end:
            return False
    return True


def _provider_for(cfg):
    from . import providers

    return providers.provider_for(
        str(getattr(cfg, "base_url", "") or ""),
        str(getattr(cfg, "model", "") or ""))


def _is_hosted(cfg) -> bool:
    try:
        from .config import is_hosted
        return bool(is_hosted(cfg))
    except Exception:
        return False


def _explicit_task_profile(cfg) -> str:
    """The caller-selected task profile locked onto ``cfg``, or ""."""
    return str(getattr(cfg, "_explicit_task_profile", "") or "").strip()


def cheap_subagent_model(cfg) -> str:
    """The provider's VERIFIED cheap helper model, or "" (ARCH-15: never an
    unvalidated hardcoded id).

    An explicitly profiled task (``task(role=..., profile=...)``) is never
    offered a cheap-helper substitution: its configured model is honored
    verbatim."""
    if _explicit_task_profile(cfg):
        return ""
    try:
        provider = _provider_for(cfg)
        return _cheap_helper_model(cfg, provider, provider.economics)
    except Exception:
        return ""


def _always_reasoning_model(model_id: str) -> bool:
    """Reasoner-family models (DeepSeek reasoner / R1 distills) think on every
    turn, whatever the config's disable_thinking flag says."""
    m = str(model_id or "").lower()
    return "reasoner" in m or "-r1" in m or m.startswith("r1")


def _known_provider_model(provider, base_url: str, model_id: str) -> bool:
    """Whether ``model_id`` is verifiably a real model for this provider.

    Zero-network evidence, in order: the provider preset's published model
    list, the on-disk models.dev catalog, or the built-in price table. A
    hardcoded id with no evidence anywhere is NOT swappable (ARCH-15)."""
    from . import providers

    mid = str(model_id or "").strip()
    if not mid:
        return False
    pid = str(getattr(provider, "id", "") or "")
    try:
        for preset in providers.provider_presets():
            if str(preset.get("id") or "") == pid \
                    and mid in (preset.get("models") or []):
                return True
    except Exception:
        pass
    try:
        from . import model_catalog
        if model_catalog.lookup_model_meta(base_url, mid, allow_fetch=False):
            return True
    except Exception:
        pass
    lowered = mid.lower()
    for needle, *_rest in getattr(providers, "_MODEL_PRICES", ()):
        if needle in lowered:
            return True
    return False


def _cheap_helper_model(cfg, provider, econ) -> str:
    """The cheap helper model to actually route to, or "".

    An explicit user override (``cfg.cheap_subagent_model``) is trusted as
    configured. The provider's economics candidate is used only when it is a
    verified real model AND -- when both prices are known -- actually cheaper
    than the active model, so a stale or hallucinated id can never silently
    replace the session model."""
    if _explicit_task_profile(cfg):
        return ""
    override = str(getattr(cfg, "cheap_subagent_model", "") or "").strip()
    if override:
        return override
    candidate = str(getattr(econ, "cheap_subagent_model", "") or "").strip()
    if not candidate:
        return ""
    base_url = str(getattr(cfg, "base_url", "") or "")
    if not _known_provider_model(provider, base_url, candidate):
        return ""
    try:
        from . import providers
        cand_prices, cand_src = providers.default_prices_with_source(
            base_url, candidate)
        cur_prices, cur_src = providers.default_prices_with_source(
            base_url, str(getattr(cfg, "model", "") or ""))
        if cand_src and cur_src:
            cand_out = float(cand_prices.get("price_output_per_mtok") or 0)
            cur_out = float(cur_prices.get("price_output_per_mtok") or 0)
            if cand_out > 0 and cur_out > 0 and cand_out >= cur_out:
                return ""
    except Exception:
        pass
    return candidate


def cache_status_for(cfg, last_hit_at: float,
                     now_utc: datetime | None = None,
                     ttl_s: int | None = None) -> CacheTTLStatus:
    """Build a :class:`CacheTTLStatus` from the last observed cache hit.

    Purely in-memory: the GUI calls this on every ``/api/state`` poll and no
    disk read happens here.
    """
    provider = _provider_for(cfg)
    ttl = int(ttl_s if ttl_s is not None
              else (provider.economics.cache_ttl_seconds or 300))
    ttl = max(1, ttl)
    last = float(last_hit_at or 0.0)
    pid = str(provider.id or "local")
    if not _is_hosted(cfg):
        return CacheTTLStatus("local", 0.0, ttl, pid, last)
    if last <= 0:
        return CacheTTLStatus("cold", 0.0, ttl, pid, last)
    now = _as_utc(now_utc).timestamp()
    remaining = ttl - (now - last)
    if remaining <= 0:
        return CacheTTLStatus("cold", 0.0, ttl, pid, last)
    expiring_under = max(60.0, ttl * 0.25)
    state = "expiring" if remaining <= expiring_under else "warm"
    return CacheTTLStatus(state, round(float(remaining), 3), ttl, pid, last)


def _current_effort(cfg) -> str:
    effort = str(getattr(cfg, "reasoning_effort", "default") or "default")
    return effort if effort in _EFFORT_LADDER else _DEFAULT_EFFORT_RUNG


def _step_down_effort(effort: str) -> str:
    try:
        index = _EFFORT_LADDER.index(effort)
    except ValueError:
        return "medium"
    return _EFFORT_LADDER[min(index + 1, len(_EFFORT_LADDER) - 1)]


def _budget_pressure(cfg, cache_status: CacheTTLStatus | None,
                     prompt_tokens: int) -> bool:
    """Whether to spend a reasoning-effort rung before touching the model."""
    optimization = str(getattr(cfg, "cost_optimization", "auto") or "auto")
    if optimization.strip().lower() == "aggressive":
        return True
    try:
        max_cost = float(getattr(cfg, "max_cost", 0) or 0)
    except (TypeError, ValueError):
        max_cost = 0.0
    if max_cost <= 0:
        return False
    if cache_status is not None and cache_status.state in ("cold", "expiring"):
        return True
    try:
        window = int(getattr(cfg, "context_tokens", 0) or 0)
    except (TypeError, ValueError):
        window = 0
    return bool(window and prompt_tokens >= window * 0.6)


def _strip_background_suffixes(model: str, suffixes) -> str:
    out = str(model or "")
    for suffix in suffixes or ():
        if suffix and out.endswith(suffix):
            return out[:-len(suffix)]
    return out


def select_cost_route(
    cfg,
    *,
    role: str = "worker",
    background: bool = False,
    prompt_tokens: int = 0,
    expected_output_tokens: int | None = None,
    is_reasoning_turn: bool = True,
    cache_status: CacheTTLStatus | None = None,
    now_utc: datetime | None = None,
    semantic_specialty: str = "",
    semantic_complexity: str = "",
    semantic_telemetry: dict | None = None,
    spent_usd: float = 0.0,
    deadline_s: float | None = None,
    policy_res=None,
    explicit_profile: bool = False,
) -> CostRoutingDecision:
    """Choose the cheapest safe model/effort/tier for one hosted request.

    Ladder (never applied to local servers or flat-rate plans):
    0. Flat-rate plans keep the active model and effort untouched.
    1. Fresh subagents/scouts go to the provider's cheap helper model first,
       but only when it is explicitly configured or verified real and cheaper
       (never a hardcoded unvalidated id).
    2. A budget-pressured active session steps effort down before switching
       its model, protecting the warm 90-95% prompt-prefix cache.
    3. Latency-tolerant work may use flex/batch, with the Qwen non-stacking
       cache-vs-batch comparison.
    4. DeepSeek non-reasoning turns disable thinking; off-peak is reported.
    5. A context-cliff warning fires at >= 85% of the provider's cliff.

    ``semantic_specialty`` / ``semantic_complexity`` / ``semantic_telemetry``
    are the advisory semantic-router recommendation (WP-8302); they are echoed
    onto the returned decision for telemetry and NEVER change the cost routing.
    """
    telemetry = dict(semantic_telemetry or {})
    # WP-9618: the one explicit policy resolver runs before any dispatch. No
    # policy configured (empty model_policy_mode) -> legacy behavior untouched.
    policy_mode = str(getattr(cfg, "model_policy_mode", "") or "").strip().lower()
    try:
        from . import model_policy as mp
        if policy_res is not None:
            if getattr(policy_res, "configured", False):
                decision = policy_res.decision
                if decision is None or not decision.allowed:
                    reasons = ", ".join(decision.reasons) if decision else "denied"
                    raise mp.ModelPolicyError(
                        f"model policy denied dispatch: {reasons}")
                policy_mode = str(decision.mode or policy_mode)
            else:
                policy_res = None
        else:
            policy_mode = mp.cfg_policy_mode(cfg)
            if policy_mode:
                policy_res = mp.resolve_cfg_route(
                    cfg, role=role,
                    expected_input_tokens=prompt_tokens or None,
                    expected_output_tokens=expected_output_tokens,
                    endpoint_scope=str(getattr(cfg, "base_url", "") or ""),
                    spent_usd=float(spent_usd or 0.0),
                    deadline_s=deadline_s)
                decision = policy_res.decision
                if decision is None or not decision.allowed:
                    reasons = ", ".join(decision.reasons) if decision else "denied"
                    raise mp.ModelPolicyError(
                        f"model policy denied dispatch: {reasons}")
    except Exception:
        if policy_mode or policy_res is not None:
            raise
        policy_res = None

    effective_cfg = cfg
    if policy_res is not None and policy_res.route is not None:
        pr = policy_res.route
        ep_diff = (str(pr.endpoint or "").rstrip("/")
                   != str(getattr(cfg, "base_url", "") or "").rstrip("/"))
        prof_diff = bool(
            policy_res.selected_profile
            and policy_res.selected_profile != str(
                getattr(cfg, "active_profile", "") or ""))
        if ep_diff or prof_diff or (bool(pr.local) and _is_hosted(cfg)):
            from . import model_policy as mp
            effective_cfg = mp.apply_route_to_cfg(
                cfg, pr, selected_profile=policy_res.selected_profile)

    def _f(value, default: float) -> float:
        try:
            return float(value)
        except (TypeError, ValueError):
            return default

    specialty = str(semantic_specialty
                    or telemetry.get("specialty", "") or "")
    complexity = str(semantic_complexity
                     or telemetry.get("complexity", "") or "")
    router_backend = str(telemetry.get("router_backend", "heuristic")
                         or "heuristic")
    router_confidence = _f(telemetry.get("router_confidence", 1.0), 1.0)
    router_latency_ms = _f(telemetry.get("router_latency_ms", 0.0), 0.0)
    router_fallback_reason = str(telemetry.get("router_fallback_reason", "")
                                 or "")

    provider = _provider_for(effective_cfg)
    econ = provider.economics
    provider_id = str(provider.id or "")
    optimization = str(getattr(effective_cfg, "cost_optimization", "auto")
                       or "auto").strip().lower()
    plan = str(getattr(effective_cfg, "provider_plan", "") or "").strip().lower()
    flat_rate = plan in ("glm-coding-plan", "flat-rate")
    current_model = str(getattr(effective_cfg, "model", "") or "")
    selected_model = current_model
    policy_route = (policy_res.route if policy_res is not None
                    and policy_res.route is not None else None)
    policy_locked = policy_route is not None
    if policy_locked:
        selected_model = policy_route.model
    selected_effort = _current_effort(effective_cfg)
    service_tier = "standard"
    disable_thinking: bool | None = None
    reasons: list[str] = []
    policy_kw = {}
    if policy_res is not None and policy_res.decision is not None:
        decision = policy_res.decision
        policy_kw = {
            "policy_mode": decision.mode,
            "policy_reasons": tuple(decision.reasons),
            "policy_route": (decision.route.key if decision.route else ""),
            "policy_explanation": decision.explanation,
            "policy_uncertainty": tuple(decision.uncertainty),
            "optimization_hints": tuple(decision.optimization_hints),
            "rate_limit_rpm": (policy_route.rate_limit_rpm
                               if policy_route is not None else None),
            "rate_limit_tpm": (policy_route.rate_limit_tpm
                               if policy_route is not None else None),
            "capability_fields": (policy_route.capability_fields
                                  if policy_route is not None else ()),
            "capability_stale": (policy_route.capability_stale
                                 if policy_route is not None else ()),
        }

    is_local_route = (policy_route is not None and bool(policy_route.local))
    if is_local_route or not _is_hosted(effective_cfg):
        return CostRoutingDecision(
            selected_model=selected_model, selected_effort=selected_effort,
            service_tier="standard", disable_thinking=None,
            use_explicit_cache=False, cache_ttl="5m", off_peak_active=False,
            flat_rate_plan=False, context_cliff_warning="",
            reason=("local endpoint: hosted cost routing is disabled"
                    + ("; model policy " + policy_mode + " route "
                       + policy_route.key if policy_route is not None else "")),
            specialty=specialty, complexity=complexity,
            router_backend=router_backend, router_confidence=router_confidence,
            router_latency_ms=router_latency_ms,
            router_fallback_reason=router_fallback_reason,
            **policy_kw)

    off_peak_active = bool(
        provider_id == "deepseek" and is_deepseek_off_peak(now_utc))

    if flat_rate:
        # Flat-rate plans already pay one price: throttling only hurts quality.
        reasons.append("flat-rate plan: keeping the active model and effort")
    elif optimization == "off":
        reasons.append("cost optimization off")
    else:
        # 1. Cheap helpers first: zero parent-cache loss. The candidate must
        # be explicitly configured or verified real (ARCH-15) -- never a
        # hardcoded unvalidated id. A policy-selected route (especially the
        # fixed-model pin) is NEVER swapped for a cheaper helper.
        if (not policy_locked and not explicit_profile
                and not _explicit_task_profile(effective_cfg)
                and role in _CHEAP_ROLES):
            helper = _cheap_helper_model(cfg, provider, econ)
            if helper:
                selected_model = helper
                reasons.append(f"{role}: cheap helper model")
        # Kimi's 2x highspeed variants are pointless on background work.
        if not policy_locked and background and econ.avoid_background_suffixes:
            stripped = _strip_background_suffixes(
                selected_model, econ.avoid_background_suffixes)
            if stripped != selected_model:
                selected_model = stripped
                reasons.append("background: dropped a highspeed suffix")
        # 2. Effort step-down before a model switch on the active session.
        if role not in _CHEAP_ROLES and _budget_pressure(
                cfg, cache_status, prompt_tokens):
            stepped = _step_down_effort(selected_effort)
            if stepped != selected_effort:
                selected_effort = stepped
                reasons.append("budget pressure: stepped effort down first")
        # 3. Latency-tolerant service tiers.
        latency_tolerant = background or role in _LATENCY_TOLERANT_ROLES
        explicit_tier = str(getattr(cfg, "service_tier", "auto")
                            or "auto").strip().lower()
        if explicit_tier in ("standard", "flex", "batch"):
            # An explicit tier is honoured only where the provider actually
            # supports it (flex on OpenAI/Gemini, batch on Anthropic/Qwen/
            # Gemini); an unsupported request falls back to standard instead
            # of sending a tier the API would reject or silently ignore.
            tier_supported = (
                explicit_tier == "standard"
                or (explicit_tier == "flex" and econ.flex_discount_pct > 0)
                or (explicit_tier == "batch" and econ.batch_discount_pct > 0))
            if tier_supported:
                service_tier = explicit_tier
                reasons.append(f"explicit service_tier={explicit_tier}")
            else:
                reasons.append(
                    f"service_tier={explicit_tier} unsupported by provider; "
                    "kept standard")
        elif latency_tolerant:
            # Qwen/DashScope: cache and batch do not stack, so a warm cache
            # (60% read discount) can beat the 50% batch discount.
            warm_cache_wins = (
                not econ.batch_stacks_with_cache
                and cache_status is not None
                and cache_status.state == "warm"
                and econ.cached_discount_pct >= econ.batch_discount_pct > 0)
            if warm_cache_wins:
                service_tier = "standard"
                reasons.append("warm cache beats a non-stacking batch")
            elif econ.flex_discount_pct > 0 and (
                    econ.batch_discount_pct <= 0
                    or econ.flex_discount_pct >= econ.batch_discount_pct):
                service_tier = "flex"
                reasons.append("latency-tolerant: flex tier")
            elif econ.batch_discount_pct > 0:
                service_tier = "batch"
                reasons.append("latency-tolerant: batch tier")
        # 4. DeepSeek non-reasoning turns save the hidden-thinking spend.
        # The caller's ``is_reasoning_turn`` derives from cfg.disable_thinking,
        # which this router itself influences -- circular. Reasoner-family
        # models ALWAYS think, so their reasoning state comes from the model
        # id, never from the flag (ARCH-15).
        reasoning_turn = bool(is_reasoning_turn) \
            or _always_reasoning_model(selected_model)
        if provider_id == "deepseek" and econ.supports_thinking_toggle \
                and not reasoning_turn:
            disable_thinking = True
            reasons.append("DeepSeek non-reasoning turn: thinking disabled")

    # 5. Context cliff guard is advisory here; ContextManager performs the
    # proactive EoCC compaction before the request crosses the cliff.
    warning = ""
    try:
        cliff = int(econ.context_cliff_tokens or 0)
    except (TypeError, ValueError):
        cliff = 0
    if cliff > 0 and prompt_tokens >= int(cliff * 0.85):
        warning = (
            f"{prompt_tokens:,} prompt tokens is >= 85% of "
            f"{provider.label or provider_id or 'provider'}'s "
            f"{cliff:,}-token price cliff; compacting before the next turn.")

    use_explicit_cache = (optimization != "off"
                          and str(provider.cache_mode) == "explicit")
    cache_ttl = "5m"
    want_ttl = str(getattr(cfg, "prompt_cache_ttl", "5m") or "5m")
    if want_ttl == "1h" and (not provider.ttls or "1h" in provider.ttls):
        cache_ttl = "1h"
    if policy_locked:
        # The resolver's route is authoritative at wire time; no ladder step
        # may switch to another model behind the user's selected policy.
        selected_model = policy_route.model
        reasons.append(f"model policy {policy_mode}: route {policy_route.key}")
    if not reasons:
        reasons.append("no cheaper safe route for this request")
    return CostRoutingDecision(
        selected_model=selected_model,
        selected_effort=selected_effort,
        service_tier=service_tier,
        disable_thinking=disable_thinking,
        use_explicit_cache=use_explicit_cache,
        cache_ttl=cache_ttl,
        off_peak_active=off_peak_active,
        flat_rate_plan=flat_rate,
        context_cliff_warning=warning,
        reason="; ".join(reasons),
        specialty=specialty,
        complexity=complexity,
        router_backend=router_backend,
        router_confidence=router_confidence,
        router_latency_ms=router_latency_ms,
        router_fallback_reason=router_fallback_reason,
        **policy_kw,
    )


# --------------------------------------------------------------------------
# WP-9306 — Optional hosted economy routing contract (frozen, workstream A)
# --------------------------------------------------------------------------
#
# ``rank_completion_routes`` is the PURE, deterministic completion-cost
# contract consumed by ``model_policy.resolve_route`` (the single decision
# authority). It ranks ALREADY-ELIGIBLE WP-9618 candidates by expected spend
# per *verified* completion over a bounded decision tree and returns an
# immutable ``wp9306.decision.v1`` record.
#
# Hard rules frozen here (plan §2/§4):
#
# * ``Decimal`` arithmetic only; no float pricing reaches a decision field.
# * Success probability comes ONLY from observed verification outcomes
#   (``RouteCompletionEvidence``); static capability scores and self-reported
#   model confidence NEVER establish completion probability.
# * Unsupported, stale, unpriced or unbounded candidates are treated
#   conservatively; with insufficient comparative evidence the eligible
#   configured route is retained and the uncertainty is exposed.
# * Zero verified completion probability is nonviable.
# * Sunk spend stays in root reporting/remaining-cap checks; it is never
#   re-charged into forward comparisons.
# * Flat-rate and local routes sit outside the hosted metered comparison.
# * Deterministic tie-break: eligible current route first, then configured
#   order; switching requires a defensible advantage (no oscillation).
# * Projected savings are advisory and separate from financial settlement.
# * Route identifiers are redacted tokens; the record never carries
#   credentials, prompts, private paths or raw policy signatures.

WP9306_DECISION_SCHEMA = "wp9306.decision.v1"

# Stable exclusion/reason codes (frozen vocabulary; never renamed casually).
WP9306_REASON_LOCAL = "local_route"
WP9306_REASON_FLAT_RATE = "flat_rate_plan"
WP9306_REASON_PRICE_UNKNOWN = "price_unknown"
WP9306_REASON_PRICE_STALE = "price_version_changed"
WP9306_REASON_MODEL_STALE = "model_version_changed"
WP9306_REASON_RATES_UNDATED = "undated_rates"
WP9306_REASON_SAMPLES = "insufficient_samples"
WP9306_REASON_STALE = "stale_evidence"
WP9306_REASON_ZERO_COMPLETION = "zero_completion_probability"
WP9306_REASON_QUALITY_FLOOR = "quality_floor"
WP9306_REASON_DEADLINE = "deadline_exceeded"
WP9306_REASON_LIABILITY = "max_liability_exceeded"
WP9306_REASON_SPEND_CAP = "spend_cap"
WP9306_REASON_NO_ADVANTAGE = "no_defensible_advantage"
WP9306_REASON_KEEP_CURRENT = "keep_current_route"
WP9306_REASON_ADVANTAGE = "defensible_cost_advantage"
WP9306_REASON_RETAIN_UNCERTAIN = "insufficient_evidence_retain_current"
WP9306_REASON_BATCH = "batch_unavailable"
WP9306_REASON_CURRENT_INFEASIBLE = "current_route_infeasible"

# Exclusion codes that make the CURRENT route known-infeasible (not merely
# unevidenced): retaining it would continue a verified failure or an unsafe
# spend, so selection moves to the best feasible candidate instead.
_WP9306_HARD_INFEASIBLE = frozenset({
    WP9306_REASON_ZERO_COMPLETION, WP9306_REASON_LIABILITY,
    WP9306_REASON_SPEND_CAP, WP9306_REASON_DEADLINE,
    WP9306_REASON_QUALITY_FLOOR, WP9306_REASON_PRICE_STALE,
    WP9306_REASON_MODEL_STALE,
})


def _dec(value: Any) -> Decimal | None:
    """Exact Decimal from a number/string; ``None`` when absent/invalid.

    Floats convert through ``str`` so binary noise never enters a decision.
    """
    if value is None:
        return None
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    if isinstance(value, bool):
        return None
    try:
        out = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return out if out.is_finite() else None


def redact_route_id(route_key: str) -> str:
    """Stable, non-reversible route token for decision records/receipts.

    Deterministic for the same key (receipts stay comparable) but never
    exposes the endpoint, model, credential or any private path.
    """
    digest = hashlib.sha256(str(route_key or "").encode("utf-8")).hexdigest()
    return f"rt_{digest[:16]}"


@dataclass(frozen=True)
class RouteCompletionEvidence:
    """Observed per-route completion/cost evidence (WP-9306 §2).

    ``verified_completions``/``verified_failures`` count INDEPENDENTLY
    verified outcomes only. A missing value is unknown -- never zero and
    never inferred from capability scores. Cost components are exact
    ``Decimal`` USD amounts dated by ``price_version``/``model_version``;
    ``dated_rates=False`` marks undated (stale-by-default) pricing.
    """

    sample_count: int = 0
    verified_completions: int = 0
    verified_failures: int = 0
    last_observed_at: float | None = None
    calibration_version: str = ""
    price_version: str = ""
    model_version: str = ""
    dated_rates: bool = False
    cache_state: str = ""              # "warm" | "cold" | "" (unknown)
    service_tier: str = "standard"
    request_cost_usd: Decimal | None = None
    cache_write_cost_usd: Decimal | None = None
    cache_storage_cost_usd: Decimal | None = None
    reconstruction_cost_usd: Decimal | None = None
    verification_cost_usd: Decimal | None = None
    tool_cost_usd: Decimal | None = None
    escalation_cost_usd: Decimal | None = None

    def __post_init__(self) -> None:
        for name in ("request_cost_usd", "cache_write_cost_usd",
                     "cache_storage_cost_usd", "reconstruction_cost_usd",
                     "verification_cost_usd", "tool_cost_usd",
                     "escalation_cost_usd"):
            val = getattr(self, name)
            if val is not None and not isinstance(val, Decimal):
                object.__setattr__(self, name, _dec(val))
        for name in ("sample_count", "verified_completions",
                     "verified_failures"):
            val = int(getattr(self, name) or 0)
            object.__setattr__(self, name, max(0, val))

    @property
    def observed_attempts(self) -> int:
        return self.verified_completions + self.verified_failures

    def completion_probability(self) -> Decimal | None:
        """Verified completion probability, or ``None`` when unobserved."""
        n = self.observed_attempts
        if n <= 0:
            return None
        return Decimal(self.verified_completions) / Decimal(n)


@dataclass(frozen=True)
class EconomyPolicy:
    """Bounded decision-tree policy (WP-9306 §2). Validated and finite."""

    max_attempts: int = 3
    max_escalations: int = 1
    min_samples: int = 5
    max_evidence_age_s: float = 604800.0     # 7 days
    min_switch_advantage: float = 0.02       # 2% defensible advantage
    min_completion_rate: Decimal | None = None  # quality floor (observed)
    max_liability_usd: Decimal | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "max_attempts", max(1, int(self.max_attempts)))
        object.__setattr__(self, "max_escalations",
                           max(0, int(self.max_escalations)))
        object.__setattr__(self, "min_samples", max(1, int(self.min_samples)))
        age = _dec(self.max_evidence_age_s)
        object.__setattr__(self, "max_evidence_age_s",
                           float(age) if age is not None else 604800.0)
        adv = _dec(self.min_switch_advantage)
        object.__setattr__(self, "min_switch_advantage",
                           float(adv) if adv is not None else 0.02)
        if self.min_completion_rate is not None \
                and not isinstance(self.min_completion_rate, Decimal):
            object.__setattr__(self, "min_completion_rate",
                               _dec(self.min_completion_rate))
        if self.max_liability_usd is not None \
                and not isinstance(self.max_liability_usd, Decimal):
            object.__setattr__(self, "max_liability_usd",
                               _dec(self.max_liability_usd))


@dataclass(frozen=True)
class EconomyContext:
    """Frozen input for :func:`rank_completion_routes` (WP-9306 §2).

    Built by ``model_policy.resolve_cfg_route`` from the configured economy
    settings, candidate routes and read-only evidence. ``evidence`` maps
    ``Route.key`` -> :class:`RouteCompletionEvidence`. ``spent_usd`` is the
    root-reported sunk spend (reporting/cap checks only, never re-charged
    forward). ``now`` keeps the function deterministic for fixtures.
    """

    current_route_key: str = ""
    evidence: Mapping[str, RouteCompletionEvidence] = field(
        default_factory=dict)
    policy: EconomyPolicy = field(default_factory=EconomyPolicy)
    remaining_deadline_s: float | None = None
    spent_usd: Decimal | None = None
    spend_cap_usd: Decimal | None = None
    restriction_ids: tuple[str, ...] = ()
    attempt_allowance: int | None = None
    flat_rate_keys: frozenset = frozenset()
    task_class: str = ""
    now: float | None = None


@dataclass(frozen=True)
class RouteExclusion:
    """One excluded candidate: redacted id + stable reason codes."""

    route_id: str
    route_key: str = ""          # never serialized; internal mapping only
    reasons: tuple[str, ...] = ()

    def to_dict(self) -> dict:
        return {"route_id": self.route_id, "reasons": list(self.reasons)}


@dataclass(frozen=True)
class WP9306Decision:
    """Immutable ``wp9306.decision.v1`` record (WP-9306 §2, frozen).

    Safe to log and persist: route identifiers are redacted tokens; no
    credentials, prompts, private paths or raw policy signatures appear.
    ``selected_route``/``current_route`` carry the actual WP-9618 ``Route``
    objects for the caller's dispatch path and are excluded from
    serialization. Money fields are ``Decimal``; ``to_dict`` renders them
    as exact strings.
    """

    schema: str = WP9306_DECISION_SCHEMA
    selected_route_id: str = ""
    current_route_id: str = ""
    selected_route: Any = field(default=None, repr=False, compare=False)
    current_route: Any = field(default=None, repr=False, compare=False)
    excluded: tuple[RouteExclusion, ...] = ()
    reasons: tuple[str, ...] = ()
    uncertainty: tuple[str, ...] = ()
    explanation: str = ""
    # Expected completion-cost accounting (exact Decimal USD).
    expected_spend_usd: Decimal | None = None
    expected_cost_per_completion_usd: Decimal | None = None
    completion_probability: Decimal | None = None
    cost_components: Mapping[str, Decimal] = field(default_factory=dict)
    projected_savings_usd: Decimal | None = None
    sunk_spend_usd: Decimal | None = None
    settlement_authoritative: bool = False   # projections never settle money
    # Evidence provenance and versions.
    sample_count: int = 0
    confidence: str = ""
    evidence_expiry: float | None = None
    price_version: str = ""
    model_version: str = ""
    calibration_version: str = ""
    cache_state: str = ""
    tier_recommendation: str = "standard"
    eligibility: tuple[str, ...] = ()
    # Bounds carried from the root context.
    attempt_allowance: int | None = None
    remaining_deadline_s: float | None = None
    restriction_ids: tuple[str, ...] = ()
    computed_at: float = 0.0

    def to_dict(self) -> dict:
        """JSON-safe projection (Decimals as exact strings; no Route objs)."""
        return {
            "schema": self.schema,
            "selected_route_id": self.selected_route_id,
            "current_route_id": self.current_route_id,
            "excluded": [e.to_dict() for e in self.excluded],
            "reasons": list(self.reasons),
            "uncertainty": list(self.uncertainty),
            "explanation": self.explanation,
            "expected_spend_usd": (str(self.expected_spend_usd)
                                   if self.expected_spend_usd is not None
                                   else None),
            "expected_cost_per_completion_usd": (
                str(self.expected_cost_per_completion_usd)
                if self.expected_cost_per_completion_usd is not None
                else None),
            "completion_probability": (str(self.completion_probability)
                                       if self.completion_probability
                                       is not None else None),
            "cost_components": {k: str(v)
                                for k, v in sorted(self.cost_components.items())},
            "projected_savings_usd": (str(self.projected_savings_usd)
                                      if self.projected_savings_usd is not None
                                      else None),
            "sunk_spend_usd": (str(self.sunk_spend_usd)
                               if self.sunk_spend_usd is not None else None),
            "settlement_authoritative": bool(self.settlement_authoritative),
            "sample_count": int(self.sample_count),
            "confidence": self.confidence,
            "evidence_expiry": self.evidence_expiry,
            "price_version": self.price_version,
            "model_version": self.model_version,
            "calibration_version": self.calibration_version,
            "cache_state": self.cache_state,
            "tier_recommendation": self.tier_recommendation,
            "eligibility": list(self.eligibility),
            "attempt_allowance": self.attempt_allowance,
            "remaining_deadline_s": self.remaining_deadline_s,
            "restriction_ids": list(self.restriction_ids),
            "computed_at": self.computed_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> WP9306Decision:
        """Reconstruct a decision record from its serialized projection."""
        comps = {str(k): _dec(v) for k, v in
                 (data.get("cost_components") or {}).items()}
        return cls(
            schema=str(data.get("schema") or WP9306_DECISION_SCHEMA),
            selected_route_id=str(data.get("selected_route_id") or ""),
            current_route_id=str(data.get("current_route_id") or ""),
            excluded=tuple(
                RouteExclusion(route_id=str(e.get("route_id") or ""),
                               reasons=tuple(str(r) for r in
                                             (e.get("reasons") or ())))
                for e in (data.get("excluded") or ())),
            reasons=tuple(str(r) for r in (data.get("reasons") or ())),
            uncertainty=tuple(str(u) for u in (data.get("uncertainty") or ())),
            explanation=str(data.get("explanation") or ""),
            expected_spend_usd=_dec(data.get("expected_spend_usd")),
            expected_cost_per_completion_usd=_dec(
                data.get("expected_cost_per_completion_usd")),
            completion_probability=_dec(data.get("completion_probability")),
            cost_components={k: v for k, v in comps.items()
                             if v is not None},
            projected_savings_usd=_dec(data.get("projected_savings_usd")),
            sunk_spend_usd=_dec(data.get("sunk_spend_usd")),
            settlement_authoritative=bool(
                data.get("settlement_authoritative", False)),
            sample_count=int(data.get("sample_count") or 0),
            confidence=str(data.get("confidence") or ""),
            evidence_expiry=(float(data["evidence_expiry"])
                             if data.get("evidence_expiry") is not None
                             else None),
            price_version=str(data.get("price_version") or ""),
            model_version=str(data.get("model_version") or ""),
            calibration_version=str(data.get("calibration_version") or ""),
            cache_state=str(data.get("cache_state") or ""),
            tier_recommendation=str(data.get("tier_recommendation")
                                    or "standard"),
            eligibility=tuple(str(x) for x in (data.get("eligibility") or ())),
            attempt_allowance=(int(data["attempt_allowance"])
                               if data.get("attempt_allowance") is not None
                               else None),
            remaining_deadline_s=(float(data["remaining_deadline_s"])
                                  if data.get("remaining_deadline_s")
                                  is not None else None),
            restriction_ids=tuple(str(x)
                                  for x in (data.get("restriction_ids") or ())),
            computed_at=float(data.get("computed_at") or 0.0),
        )


def _evidence_stale(ev: RouteCompletionEvidence, *, now: float,
                    policy: EconomyPolicy) -> bool:
    if ev.last_observed_at is None:
        return True
    return (now - float(ev.last_observed_at)) > float(policy.max_evidence_age_s)


def _attempt_component_costs(route: Any, ev: RouteCompletionEvidence | None,
                             ) -> tuple[Decimal, Decimal, Decimal, Decimal,
                                        Decimal, Decimal]:
    """(request, cache_write, storage, reconstruction, verification, tools).

    Evidence components are authoritative; otherwise the route's own bounded
    estimate supplies the request cost. Unknown components stay ``None``
    inside the tuple position only when the whole request cost is unknown
    (caller excludes the route as ``price_unknown``).
    """
    request = ev.request_cost_usd if ev is not None \
        and ev.request_cost_usd is not None else None
    if request is None:
        est = None
        try:
            est = route.estimate_cost_usd(None, None)
        except Exception:
            est = None
        request = _dec(est)
    if request is None:
        return (None, None, None, None, None, None)

    def part(name: str) -> Decimal:
        val = _dec(getattr(ev, name)) if ev is not None else None
        return val if val is not None else Decimal(0)

    return (request,
            part("cache_write_cost_usd"),
            part("cache_storage_cost_usd"),
            part("reconstruction_cost_usd"),
            part("verification_cost_usd"),
            part("tool_cost_usd"))


def _expected_completion(route: Any, ev: RouteCompletionEvidence,
                         policy: EconomyPolicy) -> dict[str, Any] | None:
    """Bounded decision tree for one candidate; ``None`` when nonviable.

    ``expected_spend = Σ P(reach attempt k) × attempt cost``; the spend is
    divided by the verified completion probability within the horizon for a
    comparable bounded-policy figure. Failures/retries/escalation are
    probability-weighted; zero completion probability is nonviable.
    """
    p = ev.completion_probability()
    if p is None:
        return None
    if p <= 0:
        return None                                     # nonviable
    horizon = policy.max_attempts
    request, writes, storage, rebuild, verify, tools = \
        _attempt_component_costs(route, ev)
    if request is None:
        return None
    cold = (ev.cache_state or "").lower() != "warm"
    first = request + writes + storage + (rebuild if cold else Decimal(0)) \
        + verify + tools
    follow = request + storage + verify + tools
    expected = Decimal(0)
    fail = Decimal(1) - p
    reach = Decimal(1)
    for k in range(1, horizon + 1):
        expected += reach * (first if k == 1 else follow)
        reach *= fail
    q = reach                                          # P(fail whole horizon)
    escalation = Decimal(0)
    esc_cost = _dec(ev.escalation_cost_usd) if ev else None
    if q > 0 and policy.max_escalations > 0 and esc_cost is not None:
        # Bounded, probability-weighted escalation after the horizon.
        escalation = q * esc_cost * Decimal(min(policy.max_escalations, 1))
    total = expected + escalation
    p_complete = Decimal(1) - q
    if p_complete <= 0:
        return None
    per_completion = total / p_complete
    return {
        "expected_spend": total,
        "per_completion": per_completion,
        "probability": p,
        "components": {
            "request": request,
            "cache_writes": writes,
            "cache_storage": storage,
            "reconstruction": rebuild if cold else Decimal(0),
            "verification": verify,
            "tools": tools,
            "escalation": escalation,
        },
    }


def _confidence_for(sample_count: int, policy: EconomyPolicy) -> str:
    if sample_count >= 2 * policy.min_samples:
        return "high"
    if sample_count >= policy.min_samples:
        return "moderate"
    return "low"


def _economy_tier_recommendation(requested_tier: str) -> str:
    """The tier an economy decision may actually recommend (WP-9306 §4).

    WP9306-F03: delegates to the frozen accounting boundary
    ``provider_cache_policy.economy_tier_recommendation`` -- batch/async
    evidence stays ``batch_unavailable`` until a qualified asynchronous
    adapter is registered, so a synchronous decision never recommends
    (or claims savings from) batch. Fail closed: when the boundary is
    unavailable the answer is never ``batch``/``async``.
    """
    requested = str(requested_tier or "").strip().lower()
    try:
        from . import provider_cache_policy as pcp
        recommended = str(pcp.economy_tier_recommendation(requested)
                          or "standard").strip().lower()
    except Exception:
        recommended = ""
    if not recommended:
        return (WP9306_REASON_BATCH
                if requested in ("batch", "async", "asynchronous")
                else "standard")
    return recommended


def rank_completion_routes(
    candidates: Sequence[Any],
    context: EconomyContext | None,
) -> WP9306Decision:
    """Rank eligible WP-9618 candidates by expected spend per verified
    completion (WP-9306 §2). PURE and deterministic: identical
    ``(candidates, context)`` always yields an identical record.

    ``candidates`` are routes that already passed the WP-9618 hard
    constraints. This function adds the economy-specific exclusions, the
    bounded completion-cost comparison and the no-oscillation tie-break.
    It never widens a boundary: local-only/privacy/grant/consent denials
    happen upstream in ``resolve_route``.
    """
    context = context if isinstance(context, EconomyContext) \
        else EconomyContext()
    policy = context.policy if isinstance(context.policy, EconomyPolicy) \
        else EconomyPolicy()
    now = float(context.now if context.now is not None else time.time())
    evidence = dict(context.evidence or {})

    excluded: list[RouteExclusion] = []
    uncertainty: list[str] = []
    viable: list[tuple[int, Any, dict[str, Any]]] = []   # (idx, route, calc)
    locals_: list[tuple[int, Any]] = []
    current = None
    current_idx = -1
    current_calc: dict[str, Any] | None = None
    current_flat_rate = False
    current_evidence_ok = False

    for idx, route in enumerate(candidates or ()):
        key = str(getattr(route, "key", "") or "")
        rid = redact_route_id(key)
        reasons: list[str] = []
        if key and key == context.current_route_key:
            current = route
            current_idx = idx
        # Precedence 1: absolute boundaries already filtered upstream; local
        # routes stay selectable but outside the hosted metered comparison.
        if bool(getattr(route, "local", False)):
            locals_.append((idx, route))
            excluded.append(RouteExclusion(
                route_id=rid, route_key=key,
                reasons=(WP9306_REASON_LOCAL,)))
            if key == context.current_route_key:
                current_calc = {"expected_spend": Decimal(0),
                                "per_completion": Decimal(0),
                                "probability": Decimal(1),
                                "components": {}}
                current_evidence_ok = True
            continue
        if key in frozenset(context.flat_rate_keys or ()):
            current_flat_rate = current_flat_rate or \
                (key == context.current_route_key)
            excluded.append(RouteExclusion(
                route_id=rid, route_key=key,
                reasons=(WP9306_REASON_FLAT_RATE,)))
            continue
        ev = evidence.get(key)
        if ev is None:
            reasons.append(WP9306_REASON_SAMPLES)
            uncertainty.append(f"insufficient_evidence:{rid}")
        else:
            if _evidence_stale(ev, now=now, policy=policy):
                reasons.append(WP9306_REASON_STALE)
                uncertainty.append(f"stale_evidence:{rid}")
            if ev.price_version and str(getattr(route, "price_version", "")
                                         or "") \
                    and ev.price_version != str(route.price_version):
                reasons.append(WP9306_REASON_PRICE_STALE)
            if ev.model_version and str(getattr(route, "model_version", "")
                                        or "") \
                    and ev.model_version != str(route.model_version):
                reasons.append(WP9306_REASON_MODEL_STALE)
            if not ev.dated_rates:
                reasons.append(WP9306_REASON_RATES_UNDATED)
            if ev.observed_attempts < policy.min_samples:
                reasons.append(WP9306_REASON_SAMPLES)
                uncertainty.append(f"insufficient_samples:{rid}")
        # Deadline: a known p95 latency beyond the remaining deadline is
        # excluded (an unknown latency is NOT assumed fast).
        deadline = context.remaining_deadline_s
        lat = getattr(route, "latency_p95_s", None)
        if deadline is not None and lat is not None \
                and float(lat) > float(deadline):
            reasons.append(WP9306_REASON_DEADLINE)
        if reasons:
            excluded.append(RouteExclusion(route_id=rid, route_key=key,
                                           reasons=tuple(dict.fromkeys(
                                               reasons))))
            continue
        # Quality floor: observed completion rate only, never static scores.
        if policy.min_completion_rate is not None and ev is not None:
            p = ev.completion_probability()
            if p is not None and p < policy.min_completion_rate:
                excluded.append(RouteExclusion(
                    route_id=rid, route_key=key,
                    reasons=(WP9306_REASON_QUALITY_FLOOR,)))
                continue
        calc = _expected_completion(route, ev, policy) if ev else None
        if calc is None:
            # Unpriced or zero verified completion probability: nonviable.
            p0 = ev.completion_probability() if ev else None
            code = (WP9306_REASON_ZERO_COMPLETION
                    if p0 is not None and p0 <= 0
                    else WP9306_REASON_PRICE_UNKNOWN)
            excluded.append(RouteExclusion(route_id=rid, route_key=key,
                                           reasons=(code,)))
            uncertainty.append(f"{code}:{rid}")
            continue
        # Maximum liability / spend cap on the FORWARD expected spend.
        if policy.max_liability_usd is not None \
                and calc["expected_spend"] > policy.max_liability_usd:
            excluded.append(RouteExclusion(
                route_id=rid, route_key=key,
                reasons=(WP9306_REASON_LIABILITY,)))
            continue
        if context.spend_cap_usd is not None \
                and context.spent_usd is not None \
                and (context.spent_usd + calc["expected_spend"]
                     > context.spend_cap_usd):
            excluded.append(RouteExclusion(
                route_id=rid, route_key=key,
                reasons=(WP9306_REASON_SPEND_CAP,)))
            continue
        viable.append((idx, route, calc))
        if key == context.current_route_key:
            current_calc = calc
            current_evidence_ok = True

    # -- selection ----------------------------------------------------------
    selected = None
    selected_calc: dict[str, Any] | None = None
    reasons_out: list[str] = []

    # Is the current route known-infeasible (vs merely unevidenced)?
    current_hard = False
    if current is not None and not current_evidence_ok:
        current_hard = any(
            code in _WP9306_HARD_INFEASIBLE
            for e in excluded if e.route_key == context.current_route_key
            for code in e.reasons)

    if current is not None and current_flat_rate:
        selected = current
        reasons_out.append(WP9306_REASON_FLAT_RATE)
        reasons_out.append(WP9306_REASON_KEEP_CURRENT)
    elif current is not None and bool(
            getattr(current, "local", False)):
        # Local is already the cheapest safe route; hosted comparison cannot
        # beat $0 and must never introduce a hosted hop.
        selected = current
        selected_calc = current_calc
        reasons_out.append(WP9306_REASON_LOCAL)
        reasons_out.append(WP9306_REASON_KEEP_CURRENT)
    elif current_hard and viable:
        # The configured route is verified nonviable/unsafe: move to the best
        # feasible candidate and expose why the current route was left.
        best_idx, best_route, best_calc = min(
            viable, key=lambda t: (t[2]["per_completion"], t[0]))
        selected = best_route
        selected_calc = best_calc
        reasons_out.append(WP9306_REASON_CURRENT_INFEASIBLE)
        reasons_out.append(WP9306_REASON_ADVANTAGE)
        uncertainty.append(WP9306_REASON_CURRENT_INFEASIBLE)
    elif current is not None and not current_evidence_ok \
            and not current_hard:
        # Insufficient comparative evidence: retain the eligible configured
        # route and expose the uncertainty (fail-safe, never invent savings).
        selected = current
        selected_calc = current_calc
        reasons_out.append(WP9306_REASON_RETAIN_UNCERTAIN)
    elif viable:
        best_idx, best_route, best_calc = min(
            viable, key=lambda t: (t[2]["per_completion"], t[0]))
        if current is not None and current_calc is not None:
            baseline = current_calc["per_completion"]
            # WP9306-F09: convert through ``_dec`` (exact ``Decimal(str(...))``
            # round-trip). A raw ``Decimal(float)`` carries binary noise
            # (0.02 -> 0.020000000000000000416...) and breaks the exact
            # boundary comparison, wrongly keeping the current route at an
            # exact 2% advantage.
            advantage = _dec(policy.min_switch_advantage)
            if advantage is None:
                advantage = Decimal(0)
            threshold = baseline * (Decimal(1) - advantage)
            if best_route is current or best_idx == current_idx:
                selected = current
                selected_calc = current_calc
                reasons_out.append(WP9306_REASON_KEEP_CURRENT)
            elif best_calc["per_completion"] <= threshold:
                selected = best_route
                selected_calc = best_calc
                reasons_out.append(WP9306_REASON_ADVANTAGE)
            else:
                selected = current
                selected_calc = current_calc
                reasons_out.append(WP9306_REASON_NO_ADVANTAGE)
                reasons_out.append(WP9306_REASON_KEEP_CURRENT)
        else:
            selected = best_route
            selected_calc = best_calc
            reasons_out.append(WP9306_REASON_ADVANTAGE)
    elif locals_:
        # No hosted candidate survived; the eligible local route stays.
        sel_idx, sel_route = min(locals_, key=lambda t: t[0])
        selected = sel_route
        selected_calc = {"expected_spend": Decimal(0),
                         "per_completion": Decimal(0),
                         "probability": Decimal(1), "components": {}}
        reasons_out.append(WP9306_REASON_LOCAL)
        reasons_out.append(WP9306_REASON_KEEP_CURRENT)
    else:
        # Nothing eligible: the caller (resolve_route) denies with these
        # reasons; compliance cannot be established -> pause/refuse.
        codes = tuple(dict.fromkeys(
            code for e in excluded for code in e.reasons))
        return WP9306Decision(
            selected_route_id="", current_route_id=(
                redact_route_id(context.current_route_key)
                if context.current_route_key else ""),
            excluded=tuple(excluded),
            reasons=codes or ("no_eligible_route",),
            uncertainty=tuple(dict.fromkeys(uncertainty)),
            explanation=("no candidate satisfies the economy evidence policy; "
                         "compliance cannot be established -> pause/refuse"),
            sunk_spend_usd=_dec(context.spent_usd),
            attempt_allowance=context.attempt_allowance,
            remaining_deadline_s=context.remaining_deadline_s,
            restriction_ids=tuple(context.restriction_ids or ()),
            computed_at=now,
        )

    sel_ev = evidence.get(str(getattr(selected, "key", "") or "")) \
        if selected is not None else None
    projected = None
    if selected_calc is not None and current_calc is not None \
            and selected is not current:
        delta = current_calc["per_completion"] \
            - selected_calc["per_completion"]
        if delta > 0:
            projected = delta
    tier = "standard"
    if sel_ev is not None and sel_ev.service_tier:
        # WP9306-F03: route the tier claim through the frozen WP-9306 §4
        # accounting boundary. Batch/async evidence never survives without a
        # qualified async adapter: the decision emits the stable
        # ``batch_unavailable`` code and uses the authorized synchronous
        # alternative instead of recommending batch (or claiming synchronous
        # batch savings).
        recommended = _economy_tier_recommendation(str(sel_ev.service_tier))
        if recommended == WP9306_REASON_BATCH:
            tier = "standard"
            reasons_out.append(WP9306_REASON_BATCH)
        else:
            tier = recommended
    expiry = None
    if sel_ev is not None and sel_ev.last_observed_at is not None:
        expiry = float(sel_ev.last_observed_at) \
            + float(policy.max_evidence_age_s)
    elig_codes = [WP9306_REASON_KEEP_CURRENT if selected is current
                  else WP9306_REASON_ADVANTAGE]
    if bool(getattr(selected, "local", False)):
        elig_codes.append(WP9306_REASON_LOCAL)
    eligibility = tuple(dict.fromkeys(elig_codes))
    return WP9306Decision(
        selected_route_id=redact_route_id(
            str(getattr(selected, "key", "") or "")),
        current_route_id=(redact_route_id(context.current_route_key)
                          if context.current_route_key else ""),
        selected_route=selected,
        current_route=current,
        excluded=tuple(excluded),
        reasons=tuple(dict.fromkeys(reasons_out)),
        uncertainty=tuple(dict.fromkeys(uncertainty)),
        explanation=("expected spend per verified completion over a bounded "
                     "decision tree; observed evidence only, sunk spend kept "
                     "in root reporting"),
        expected_spend_usd=(selected_calc["expected_spend"]
                            if selected_calc else None),
        expected_cost_per_completion_usd=(
            selected_calc["per_completion"] if selected_calc else None),
        completion_probability=(selected_calc["probability"]
                                if selected_calc else None),
        cost_components=dict(selected_calc["components"])
        if selected_calc else {},
        projected_savings_usd=projected,
        sunk_spend_usd=_dec(context.spent_usd),
        settlement_authoritative=False,
        sample_count=int(sel_ev.observed_attempts) if sel_ev else 0,
        confidence=_confidence_for(
            int(sel_ev.observed_attempts) if sel_ev else 0, policy),
        evidence_expiry=expiry,
        price_version=str(getattr(selected, "price_version", "") or "")
        if selected is not None else "",
        model_version=str(getattr(selected, "model_version", "") or "")
        if selected is not None else "",
        calibration_version=str(sel_ev.calibration_version or "")
        if sel_ev else "",
        cache_state=str(sel_ev.cache_state or "") if sel_ev else "",
        tier_recommendation=tier,
        eligibility=eligibility,
        attempt_allowance=context.attempt_allowance,
        remaining_deadline_s=context.remaining_deadline_s,
        restriction_ids=tuple(context.restriction_ids or ()),
        computed_at=now,
    )
