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

from dataclasses import dataclass
from datetime import datetime, timezone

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


def cheap_subagent_model(cfg) -> str:
    """The provider's VERIFIED cheap helper model, or "" (ARCH-15: never an
    unvalidated hardcoded id)."""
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
        if not policy_locked and role in _CHEAP_ROLES:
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
