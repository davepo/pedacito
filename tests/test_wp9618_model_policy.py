"""WP-9618 hosted model capability & economic calibration policy tests.

Every fixture is sanitized and offline: no network call, no fabricated
live-verified claim, no hosted traffic. Observed values enter only through
receipts with explicit receipt ids; everything else must stay documented or
unknown.
"""
from __future__ import annotations

import pytest

from pedacito import model_policy as mp


# --------------------------------------------------------------------------
# Fixtures / helpers
# --------------------------------------------------------------------------

HOSTED_EP = "https://api.acme.test/v1"
OTHER_EP = "https://api.other.test/v1"
LOCAL_EP = "http://127.0.0.1:8080/v1"


def _store(tmp_path) -> mp.CapabilityStore:
    return mp.CapabilityStore(tmp_path / "capability_store.json")


def _route(endpoint=HOSTED_EP, model="model-a", *, provider="acme",
           local=False, **kwargs) -> mp.Route:
    return mp.Route(provider=provider, endpoint=endpoint, model=model,
                    local=local, **kwargs)


def _receipt(rid="r1", *, endpoint=HOSTED_EP, model="model-a", **fields):
    body = {"receipt_id": rid, "endpoint": endpoint, "model": model}
    body.update(fields)
    return body


# --------------------------------------------------------------------------
# Provenance discipline: documented vs observed vs unknown, zero fabrication
# --------------------------------------------------------------------------


def test_provenance_factory_refuses_fabricated_evidence():
    # Unknown never carries a number.
    m = mp.make_measurement(5.0, mp.PROVENANCE_UNKNOWN)
    assert m.value is None and m.provenance == mp.PROVENANCE_UNKNOWN
    # Observed without a receipt id is refused.
    with pytest.raises(mp.ModelPolicyError):
        mp.make_measurement(5.0, mp.PROVENANCE_OBSERVED)
    # Documented without a source label is refused.
    with pytest.raises(mp.ModelPolicyError):
        mp.make_measurement(5.0, mp.PROVENANCE_DOCUMENTED)
    # An invented provenance label is refused outright.
    with pytest.raises(mp.ModelPolicyError):
        mp.make_measurement(5.0, "live-probe")
    # A promised value that is not a number degrades to unknown.
    m = mp.make_measurement("n/a", mp.PROVENANCE_OBSERVED, source="r1")
    assert m.value is None and m.provenance == mp.PROVENANCE_UNKNOWN
    ok = mp.make_measurement(5.0, mp.PROVENANCE_OBSERVED, source="r1")
    assert ok.known and ok.samples >= 1


def test_documented_baseline_fills_unknowns_and_never_clobbers_receipts(tmp_path):
    store = _store(tmp_path)
    card = store.apply_documented(HOSTED_EP, "model-a", "docs-2026-01", {
        "latency_p50_s": 5.0,
        "context_effective_tokens": 32000,
        "price_input_per_mtok": 1.0,
        "price_output_per_mtok": 2.0,
    }, price_version="pv-1")
    assert card.value("latency_p50_s") == 5.0
    assert card.provenance("latency_p50_s") == mp.PROVENANCE_DOCUMENTED
    # Documented merge again must not touch an existing value.
    store.apply_documented(HOSTED_EP, "model-a", "docs-2026-02",
                           {"latency_p50_s": 99.0})
    assert card.value("latency_p50_s") == 5.0
    # An observed receipt supersedes the documented baseline.
    store.record_receipt(_receipt("r1", latency_s=2.0))
    assert card.value("latency_p50_s") == 2.0
    assert card.provenance("latency_p50_s") == mp.PROVENANCE_OBSERVED
    # Documented cannot clobber the observed value afterwards.
    store.apply_documented(HOSTED_EP, "model-a", "docs-2026-03",
                           {"latency_p50_s": 77.0})
    assert card.value("latency_p50_s") == 2.0


def test_receipt_requires_id_and_identity(tmp_path):
    store = _store(tmp_path)
    with pytest.raises(mp.ModelPolicyError):
        store.record_receipt({"endpoint": HOSTED_EP, "model": "model-a",
                              "latency_s": 1.0})
    with pytest.raises(mp.ModelPolicyError):
        store.record_receipt({"receipt_id": "  ", "endpoint": HOSTED_EP,
                              "model": "model-a"})
    with pytest.raises(mp.ModelPolicyError):
        store.record_receipt({"receipt_id": "r1"})


def test_cost_per_verified_outcome_and_completion_rate(tmp_path):
    store = _store(tmp_path)
    # No verified outcomes yet -> both stay unknown (no guessing).
    store.record_receipt(_receipt("r1", latency_s=2.0, actual_usd=0.30,
                                 usage_reported=True))
    card = store.card_for(HOSTED_EP, "model-a")
    assert card.value("cost_per_verified_outcome_usd") is None
    assert card.value("completion_rate") is None
    assert card.provenance("cost_per_verified_outcome_usd") == \
        mp.PROVENANCE_UNKNOWN
    # One verified success out of two decided outcomes.
    store.record_receipt(_receipt("r2", latency_s=4.0, actual_usd=0.20,
                                 usage_reported=True, verified=True))
    store.record_receipt(_receipt("r3", latency_s=3.0, actual_usd=0.10,
                                 usage_reported=True, verified=False))
    card = store.card_for(HOSTED_EP, "model-a")
    # Total spend across ALL attempts / verified successes = 0.60 / 1.
    assert card.value("cost_per_verified_outcome_usd") == pytest.approx(0.60)
    assert card.value("completion_rate") == pytest.approx(0.5)
    assert card.provenance("completion_rate") == mp.PROVENANCE_OBSERVED
    # Estimated-cost receipts are flagged, not hidden.
    store.record_receipt(_receipt("r4", estimated_usd=0.05,
                                 usage_reported=False, verified=True))
    card = store.card_for(HOSTED_EP, "model-a")
    assert card.get("cost_per_verified_outcome_usd").estimated


def test_rate_limits_and_context_stay_unknown_without_evidence(tmp_path):
    store = _store(tmp_path)
    store.record_receipt(_receipt("r1", latency_s=1.0))
    card = store.card_for(HOSTED_EP, "model-a")
    # Rate limits are documented-only in this layer: never invented.
    assert card.value("rate_limit_rpm") is None
    assert card.value("rate_limit_tpm") is None
    assert card.value("context_economical_tokens") is None
    assert "rate_limit_rpm" in card.missing_fields()


# --------------------------------------------------------------------------
# Sparse history: uncertainty shown instead of guessing
# --------------------------------------------------------------------------


def test_sparse_history_shows_uncertainty_instead_of_guessing(tmp_path):
    store = _store(tmp_path)
    card = store.apply_documented(HOSTED_EP, "model-a", "docs", {
        "context_effective_tokens": 32000,
    })
    rec = mp.recommend_settings(card, "implementation", mode="economy")
    # Confidence must stay low with a single documented field.
    assert rec.confidence < 0.5
    joined = " ".join(rec.uncertainties).lower()
    assert "tool reliability unknown" in joined
    assert "reasoning cost unknown" in joined
    # Tool-heavy mode is held back, not claimed.
    assert rec.settings["tool_mode"] == "minimal"
    # The documented window caps the budget; economical context is unknown.
    assert rec.settings["context_budget"] <= 32000
    assert any("economical" in u for u in rec.uncertainties)
    # Nothing fabricated: no reasoning budget, no batch claim.
    assert "reasoning_budget_tokens" not in rec.settings
    assert "batch_eligible" not in rec.settings


def test_recommendation_without_card_offers_only_structural_defaults():
    rec = mp.recommend_settings(None, "question")
    assert rec.confidence == 0.0
    assert not rec.stale
    assert rec.settings["tool_mode"] == "minimal"
    assert "temperature" in rec.settings
    assert any("no capability card" in u for u in rec.uncertainties)


# --------------------------------------------------------------------------
# Changed prices / model versions invalidate stale recommendations
# --------------------------------------------------------------------------


def test_changed_prices_invalidate_recommendation(tmp_path):
    store = _store(tmp_path)
    store.apply_documented(HOSTED_EP, "model-a", "docs", {
        "price_input_per_mtok": 1.0, "price_output_per_mtok": 2.0,
    }, price_version="pv-1")
    card = store.card_for(HOSTED_EP, "model-a")
    fresh = mp.recommend_settings(card, "question", price_version="pv-1")
    assert not fresh.stale and fresh.confidence > 0
    assert store.on_price_change(HOSTED_EP, "model-a", "pv-2")
    card2 = store.card_for(HOSTED_EP, "model-a")
    # Prices are cleared to unknown -- the old numbers are not reused.
    assert card2.value("price_input_per_mtok") is None
    stale = mp.recommend_settings(card2, "question", price_version="pv-2")
    assert stale.stale
    assert stale.settings == {}
    assert any("price_version_changed" in u for u in stale.uncertainties)
    # Version binding also flags staleness on an already-computed rec.
    current, reasons = mp.recommendation_current(fresh, price_version="pv-2")
    assert not current and "price_version_changed" in reasons


def test_changed_model_version_invalidates_recommendation(tmp_path):
    store = _store(tmp_path)
    store.apply_documented(HOSTED_EP, "model-a", "docs", {
        "latency_p50_s": 3.0, "tool_reliability": 0.9,
    }, model_version="mv-1")
    store.record_receipt(_receipt("r1", latency_s=2.5, tool_ok=True))
    card = store.card_for(HOSTED_EP, "model-a")
    assert card.value("latency_p50_s") is not None
    assert store.on_model_version_change(HOSTED_EP, "model-a", "mv-2")
    card2 = store.card_for(HOSTED_EP, "model-a")
    # Every measurement is cleared: a new version may behave differently.
    assert card2.value("latency_p50_s") is None
    assert card2.value("tool_reliability") is None
    assert card2.invalidated == "model_version_changed"
    stale = mp.recommend_settings(card2, "debugging", model_version="mv-2")
    assert stale.stale and stale.settings == {}
    assert stale.confidence == 0.0
    current, reasons = mp.recommendation_current(
        mp.recommend_settings(card2, "debugging"), model_version="mv-9")
    assert not current and "model_version_changed" in reasons


# --------------------------------------------------------------------------
# Fixed model: single-key pinning through retries & delegation
# --------------------------------------------------------------------------


def test_fixed_model_single_key_pins_through_retries_and_delegation(tmp_path):
    store = _store(tmp_path)
    pinned_route = _route(model="fixed-one", provider="acme",
                          credential_id="key-acme")
    other = _route(endpoint=OTHER_EP, model="fixed-two", provider="other",
                   price_input_per_mtok=0.1, price_output_per_mtok=0.2)
    routes = [pinned_route, other]
    # Only ONE provider key exists; the other provider has no grant here.
    constraints = mp.PolicyConstraints(granted_providers=frozenset({"acme"}))
    pin = mp.FixedModelPin(route=pinned_route, credential_id="key-acme")
    assert pin.credentials_needed() == ("key-acme",)

    policy = mp.ModelPolicy(store, constraints=constraints, pinned=pin)
    # Three retries of the same task: every attempt hits the pinned route.
    for attempt in (1, 2, 3):
        decision = policy.decide(mode="fixed_model", routes=routes,
                                 task_type="implementation")
        assert decision.allowed
        assert decision.route.key == pinned_route.key
        assert decision.route is pin.retry_target(attempt)
    # Delegation: children inherit the pin and cannot reroute.
    delegated = pin.delegation_target("subtask: refactor module x")
    assert delegated.key == pinned_route.key
    decision = policy.decide(mode="fixed_model", routes=[other, pinned_route],
                             current=other)
    assert decision.route.key == pinned_route.key
    # Optimizations are offered WITHOUT switching.
    assert "prompt_cache" in decision.optimization_hints
    assert "context_compaction" in decision.optimization_hints


def test_fixed_model_requires_explicit_pin():
    decision = mp.resolve_route("fixed_model", routes=[_route()])
    assert not decision.allowed
    assert "fixed_model_requires_pin" in decision.reasons


def test_fixed_model_unavailable_pin_never_switches(tmp_path):
    pinned_route = _route(model="fixed-one", available=False)
    cheap = _route(endpoint=OTHER_EP, model="cheap", provider="other",
                   price_input_per_mtok=0.05, price_output_per_mtok=0.1)
    pin = mp.FixedModelPin(route=pinned_route)
    decision = mp.resolve_route(
        "fixed_model", routes=[pinned_route, cheap], pinned=pin,
        store=_store(tmp_path))
    assert not decision.allowed
    assert decision.route is None            # never the cheap alternative
    assert "pinned_route_unavailable" in decision.reasons
    assert "route_unavailable" in decision.reasons
    # Optimizations are still offered without switching.
    assert decision.optimization_hints


def test_fixed_model_campaign_optimization_uses_measured_latency(tmp_path):
    store = _store(tmp_path)
    store.record_receipt(_receipt("r1", model="fixed-one", latency_s=12.0))
    route = _route(model="fixed-one")
    pin = mp.FixedModelPin(route=route)
    decision = mp.resolve_route("fixed_model", routes=[route], pinned=pin,
                                task_type="campaign", store=store)
    assert decision.allowed
    assert "batch_for_latency_tolerant_campaign" in decision.optimization_hints


# --------------------------------------------------------------------------
# Unavailable routes in the adaptive modes
# --------------------------------------------------------------------------


def test_adaptive_modes_skip_unavailable_routes_and_report():
    down = _route(endpoint=OTHER_EP, model="down", provider="other",
                  price_input_per_mtok=0.01, price_output_per_mtok=0.02,
                  available=False)
    up = _route(model="up", provider="acme",
                price_input_per_mtok=1.0, price_output_per_mtok=2.0)
    local = _route(endpoint=LOCAL_EP, model="local-7b", provider="local",
                   local=True)
    for mode in ("economy", "balanced", "performance"):
        decision = mp.resolve_route(mode, routes=[down, up, local])
        assert decision.allowed
        assert decision.route.key != down.key
    # Economy must not pick the unavailable (and artificially cheapest) route.
    decision = mp.resolve_route("economy", routes=[down, up, local])
    assert "economy_route_selected" in decision.reasons


def test_economy_prefers_cheapest_and_flags_unknown_prices():
    cheap = _route(endpoint=OTHER_EP, model="cheap", provider="other",
                   price_input_per_mtok=0.1, price_output_per_mtok=0.2)
    pricey = _route(model="pricey", provider="acme",
                    price_input_per_mtok=5.0, price_output_per_mtok=15.0)
    unknown = _route(endpoint="https://api.mystery.test/v1", model="mystery",
                     provider="mystery")
    decision = mp.resolve_route("economy", routes=[pricey, unknown, cheap])
    assert decision.route.key == cheap.key
    # Unknown price is not assumed cheap: it is reported as uncertainty.
    assert any("price unknown" in u for u in decision.uncertainty)


# --------------------------------------------------------------------------
# Hard invariants: no mode overrides local_only, grants, deadlines, privacy,
# spend ceilings.
# --------------------------------------------------------------------------


@pytest.mark.parametrize("mode", list(mp.POLICY_MODES))
def test_local_only_beats_every_mode(mode):
    hosted = _route()
    constraints = mp.PolicyConstraints(local_only=True)
    kwargs = {}
    if mode == "fixed_model":
        kwargs["pinned"] = mp.FixedModelPin(route=hosted)
    if mode == "hybrid":
        kwargs["consent"] = mp.HybridConsent(provider="acme", granted=True)
    if mode == "custom":
        kwargs["custom_rules"] = [mp.CustomRule(
            when={"min_input_tokens": 1}, route=hosted)]
        kwargs["expected_input_tokens"] = 10
    decision = mp.resolve_route(mode, routes=[hosted], constraints=constraints,
                                **kwargs)
    assert not decision.allowed
    assert "local_only" in decision.reasons


def test_offline_is_local_only_too():
    decision = mp.resolve_route(
        "economy", routes=[_route()],
        constraints=mp.PolicyConstraints(offline=True))
    assert not decision.allowed and "local_only" in decision.reasons


@pytest.mark.parametrize("mode", ["economy", "balanced", "performance"])
def test_spend_ceiling_is_never_overridden(mode):
    pricey = _route(price_input_per_mtok=2.0, price_output_per_mtok=4.0)
    constraints = mp.PolicyConstraints(spend_cap_usd=0.50, spent_usd=0.0)
    decision = mp.resolve_route(mode, routes=[pricey], constraints=constraints,
                                expected_input_tokens=1_000_000,
                                expected_output_tokens=10_000)
    assert not decision.allowed and "spend_cap" in decision.reasons
    # Unknown price under a strict ceiling: refuse unbounded paid work.
    unknown = _route(model="mystery", provider="mystery")
    decision = mp.resolve_route(mode, routes=[unknown], constraints=constraints)
    assert not decision.allowed and "price_unknown_under_cap" in decision.reasons
    # Known price but unbounded output: also refused under a ceiling.
    no_bound = _route(model="unbounded", provider="acme",
                      price_input_per_mtok=0.1, price_output_per_mtok=0.2)
    decision = mp.resolve_route(mode, routes=[no_bound], constraints=constraints)
    assert not decision.allowed and "cost_unbounded_under_cap" in decision.reasons


def test_grants_are_never_added_by_a_mode():
    hosted = _route(provider="beta", model="b-model")
    constraints = mp.PolicyConstraints(granted_providers=frozenset({"alpha"}))
    decision = mp.resolve_route("performance", routes=[hosted],
                                constraints=constraints)
    assert not decision.allowed and "grant_missing" in decision.reasons
    # A mode can never widen the grant set; local routes need no grant.
    local = _route(endpoint=LOCAL_EP, model="local", provider="local",
                   local=True)
    decision = mp.resolve_route("performance", routes=[local],
                                constraints=constraints)
    assert decision.allowed


def test_privacy_boundary_fails_closed_for_hosted_routes():
    locked = mp.PolicyConstraints(privacy_locked=frozenset({"secret"}))
    leaky = _route(model="leaky", allowed_categories=frozenset({"public",
                                                                 "secret"}))
    unknown_cats = _route(endpoint=OTHER_EP, model="unknown-cats",
                          provider="other")
    decision = mp.resolve_route("economy", routes=[leaky], constraints=locked)
    assert not decision.allowed and "privacy_boundary" in decision.reasons
    decision = mp.resolve_route("balanced", routes=[unknown_cats],
                                constraints=locked)
    assert not decision.allowed and "privacy_unknown" in decision.reasons
    clean = _route(model="clean", allowed_categories=frozenset({"public"}))
    decision = mp.resolve_route("economy", routes=[clean], constraints=locked)
    assert decision.allowed


def test_deadline_skips_routes_whose_known_latency_exceeds_it():
    slow = _route(model="slow", latency_p95_s=30.0,
                  price_input_per_mtok=1.0, price_output_per_mtok=2.0)
    fast = _route(endpoint=OTHER_EP, model="fast", provider="other",
                  latency_p95_s=1.0, price_input_per_mtok=1.0,
                  price_output_per_mtok=2.0)
    constraints = mp.PolicyConstraints(deadline_s=5.0)
    decision = mp.resolve_route("performance", routes=[slow, fast],
                                constraints=constraints)
    assert decision.route.key == fast.key
    decision = mp.resolve_route("economy", routes=[slow],
                                constraints=constraints)
    assert not decision.allowed and "deadline_too_tight" in decision.reasons


# --------------------------------------------------------------------------
# Manual overrides
# --------------------------------------------------------------------------


def test_manual_override_wins_but_cannot_relax_invariants():
    cheap = _route(endpoint=OTHER_EP, model="cheap", provider="other",
                   price_input_per_mtok=0.1, price_output_per_mtok=0.2)
    pricey = _route(model="pricey", provider="acme",
                    price_input_per_mtok=5.0, price_output_per_mtok=15.0)
    decision = mp.resolve_route("economy", routes=[cheap, pricey],
                                override_route=pricey)
    assert decision.allowed and decision.route.key == pricey.key
    assert "manual_override" in decision.reasons
    # The override is still bound by local-only.
    decision = mp.resolve_route(
        "economy", routes=[pricey], override_route=pricey,
        constraints=mp.PolicyConstraints(local_only=True))
    assert not decision.allowed
    assert "manual_override_refused" in decision.reasons
    assert "local_only" in decision.reasons


# --------------------------------------------------------------------------
# Hybrid: WP-9613 consent inheritance, revocation, never silent
# --------------------------------------------------------------------------


def test_hybrid_stays_local_without_consent():
    local = _route(endpoint=LOCAL_EP, model="local", provider="local",
                   local=True)
    hosted = _route()
    decision = mp.resolve_route("hybrid", routes=[local, hosted])
    assert decision.allowed and decision.route.local
    assert not decision.needs_consent and not decision.preview_required


def test_hybrid_hosted_requires_consent_and_preview():
    hosted = _route(provider="acme")
    consent = mp.HybridConsent(provider="acme", granted=True)
    decision = mp.resolve_route("hybrid", routes=[hosted], consent=consent)
    assert decision.allowed
    assert decision.needs_consent and decision.preview_required
    assert "hybrid_consent_active" in decision.reasons
    assert "preview" in decision.explanation.lower()


def test_revoked_consent_blocks_hosted_and_never_switches_silently():
    hosted = _route(provider="acme")
    granted = mp.HybridConsent(provider="acme", granted=True)
    revoked = mp.HybridConsent(provider="acme", granted=True, revoked=True)
    assert granted.active() and not revoked.active()
    decision = mp.resolve_route("hybrid", routes=[hosted], consent=revoked)
    assert not decision.allowed and decision.route is None
    assert "consent_revoked" in decision.reasons
    assert decision.needs_consent and decision.preview_required
    # Missing consent is a distinct, explicit refusal -- not a silent fallback.
    decision = mp.resolve_route("hybrid", routes=[hosted])
    assert not decision.allowed and "consent_missing" in decision.reasons
    # Expired consent blocks as well.
    expired = mp.HybridConsent(provider="acme", granted=True, expires_at=1.0)
    decision = mp.resolve_route("hybrid", routes=[hosted], consent=expired,
                                now=100.0)
    assert not decision.allowed and "consent_missing" in decision.reasons
    assert expired.status(now=100.0) == "expired"


def test_hybrid_consent_is_provider_scoped():
    hosted = _route(provider="acme")
    consent = mp.HybridConsent(provider="someone-else", granted=True)
    decision = mp.resolve_route("hybrid", routes=[hosted], consent=consent)
    assert not decision.allowed
    assert "consent_provider_mismatch" in decision.reasons


def test_consent_from_cfg_inherits_wp9613_flags():
    from types import SimpleNamespace
    cfg = SimpleNamespace(hybrid_consent=True, hybrid_consent_provider="acme")
    consent = mp.consent_from_cfg(cfg)
    assert consent is not None and consent.granted
    assert consent.provider == "acme"
    # Absence of the flag is NOT consent.
    assert mp.consent_from_cfg(SimpleNamespace()) is None
    assert mp.consent_from_cfg(None) is None
    revoked = mp.consent_from_cfg(
        SimpleNamespace(hybrid_consent=True, hybrid_consent_revoked=True))
    assert revoked.revoked and not revoked.active()


# --------------------------------------------------------------------------
# Custom mode: WP-9621 ordered-rules hook
# --------------------------------------------------------------------------


def test_custom_rules_last_satisfied_rule_wins():
    stage_a = _route(model="stage-a", provider="acme")
    stage_b = _route(endpoint=OTHER_EP, model="stage-b", provider="other")
    rules = [
        mp.CustomRule(when={"min_input_tokens": 270000}, route=stage_b,
                      name="big-input"),
        mp.CustomRule(when={"min_cumulative_spend_usd": 10.0}, route=stage_b,
                      name="spend"),
    ]
    # Both match -> the LATER satisfied rule takes precedence.
    decision = mp.resolve_route("custom", routes=[stage_a, stage_b],
                                custom_rules=rules,
                                expected_input_tokens=300000,
                                current=stage_a,
                                constraints=mp.PolicyConstraints(spent_usd=12.0))
    assert decision.allowed and decision.route.key == stage_b.key
    assert "spend" in decision.reasons        # the later rule won
    # Only the spend rule matches (small input, settled spend crossing).
    decision = mp.resolve_route(
        "custom", routes=[stage_a, stage_b], custom_rules=rules,
        expected_input_tokens=1000,
        constraints=mp.PolicyConstraints(spent_usd=12.0))
    assert decision.route.key == stage_b.key
    # No rule matches -> keep the current stage.
    decision = mp.resolve_route("custom", routes=[stage_a, stage_b],
                                custom_rules=rules, expected_input_tokens=100,
                                current=stage_a,
                                constraints=mp.PolicyConstraints(spent_usd=1.0))
    assert decision.route.key == stage_a.key
    assert "custom_keep_current" in decision.reasons


def test_custom_rules_cannot_override_constraints():
    hosted = _route(provider="acme")
    rules = [mp.CustomRule(when={"min_input_tokens": 1}, route=hosted)]
    decision = mp.resolve_route(
        "custom", routes=[hosted], custom_rules=rules,
        expected_input_tokens=10,
        constraints=mp.PolicyConstraints(local_only=True))
    assert not decision.allowed and "local_only" in decision.reasons
    # A rule targeting a route outside the authorized set is refused.
    outside = _route(endpoint=OTHER_EP, model="outside", provider="other")
    decision = mp.resolve_route(
        "custom", routes=[hosted],
        custom_rules=[mp.CustomRule(when={"min_input_tokens": 1},
                                    route=outside)],
        expected_input_tokens=10)
    assert not decision.allowed
    assert "rule_target_not_in_routes" in decision.reasons


def test_custom_mode_requires_rules_and_mapping_rules_coerce():
    decision = mp.resolve_route("custom", routes=[_route()])
    assert not decision.allowed and "no_custom_rules" in decision.reasons
    route = _route()
    decision = mp.resolve_route(
        "custom", routes=[route],
        custom_rules=[{"when": {"task_type": "review"}, "route": route,
                       "name": "review-stage"}],
        task_type="review")
    assert decision.allowed and decision.route.key == route.key


# --------------------------------------------------------------------------
# Task-type recommendations
# --------------------------------------------------------------------------


def test_all_task_types_get_recommendations():
    card = mp.CapabilityCard(HOSTED_EP, "model-a")
    card.merge_documented("docs", {
        "context_effective_tokens": 64000,
        "context_economical_tokens": 32000,
        "tool_reliability": 0.9,
        "reasoning_cost_toks": 2048,
        "latency_p50_s": 4.0,
        "completion_rate": 0.8,
    })
    for task in mp.TASK_TYPES:
        rec = mp.recommend_settings(card, task, mode="balanced")
        assert rec.task_type == task
        assert rec.settings and rec.reason
        assert rec.confidence > 0
        # Economical context wins over the effective window.
        assert rec.settings.get("context_budget", 0) <= 32000
    # A well-measured implementation task gets tool-heavy mode.
    rec = mp.recommend_settings(card, "implementation")
    assert rec.settings["tool_mode"] == "auto"
    assert rec.settings["reasoning_budget_tokens"] == 2048
    # Campaigns get a batch hint only with measured latency.
    rec = mp.recommend_settings(card, "campaign")
    assert rec.settings.get("batch_eligible") is True


def test_task_type_normalization_and_rejection():
    assert mp.normalize_task_type("UI") == "ui_work"
    assert mp.normalize_task_type("questions") == "question"
    with pytest.raises(mp.ModelPolicyError):
        mp.normalize_task_type("telepathy")
    with pytest.raises(mp.ModelPolicyError):
        mp.recommend_settings(None, "")


def test_low_tool_reliability_holds_back_tool_heavy_modes(tmp_path):
    store = _store(tmp_path)
    card = store.apply_documented(HOSTED_EP, "model-a", "docs", {
        "tool_reliability": 0.4, "context_effective_tokens": 16000,
    })
    rec = mp.recommend_settings(card, "implementation")
    assert rec.settings["tool_mode"] == "minimal"
    assert any("tool reliability low" in u for u in rec.uncertainties)


# --------------------------------------------------------------------------
# Six-mode matrix & explanations
# --------------------------------------------------------------------------


def test_mode_matrix_explains_all_six_modes():
    matrix = mp.mode_matrix()
    assert tuple(matrix) == mp.POLICY_MODES
    for mode, spec in matrix.items():
        assert spec["label"]
        assert spec["cost_posture"] and spec["allowed_routes"]
        assert spec["tradeoffs"]
        assert spec["invariants"] == list(mp.HARD_INVARIANTS)
    fixed = matrix["fixed_model"]
    assert "ONE" in fixed["allowed_routes"] or "one provider key" in \
        fixed["cost_posture"].lower() or "ONE" in fixed["cost_posture"]
    assert "pin" in fixed["allowed_routes"].lower()
    hybrid = matrix["hybrid"]
    assert "WP-9613" in hybrid["allowed_routes"] or "consent" in \
        hybrid["allowed_routes"].lower()
    assert "never" in hybrid["tradeoffs"].lower() or "never" in \
        hybrid["allowed_routes"].lower()
    custom = matrix["custom"]
    assert "WP-9621" in (custom["allowed_routes"] + custom["tradeoffs"]
                         + " ".join(custom["requires"]))
    assert mp.explain_mode("economy")["mode"] == "economy"
    with pytest.raises(mp.ModelPolicyError):
        mp.explain_mode("turbo")
    with pytest.raises(mp.ModelPolicyError):
        mp.resolve_route("turbo", routes=[_route()])


# --------------------------------------------------------------------------
# Store persistence round-trip
# --------------------------------------------------------------------------


def test_store_round_trip(tmp_path):
    path = tmp_path / "store.json"
    store = mp.CapabilityStore(path)
    store.apply_documented(HOSTED_EP, "model-a", "docs", {
        "context_effective_tokens": 32000,
        "price_input_per_mtok": 1.0, "price_output_per_mtok": 2.0,
    }, price_version="pv-1")
    store.record_receipt(_receipt("r1", latency_s=2.0, verified=True,
                                 actual_usd=0.4, usage_reported=True))
    reloaded = mp.CapabilityStore(path)
    card = reloaded.card_for(HOSTED_EP, "model-a")
    assert card is not None
    assert card.value("context_effective_tokens") == 32000
    assert card.value("latency_p50_s") == 2.0
    assert card.value("completion_rate") == 1.0
    assert card.price_version == "pv-1"
    assert reloaded.card_for(HOSTED_EP, "nope") is None


def test_policy_facade_recommend_binds_card(tmp_path):
    store = _store(tmp_path)
    store.apply_documented(HOSTED_EP, "model-a", "docs", {
        "context_effective_tokens": 16000}, price_version="pv-1")
    policy = mp.ModelPolicy(store)
    rec = policy.recommend("question", endpoint=HOSTED_EP, model="model-a",
                           price_version="pv-1")
    assert rec.task_type == "question"
    assert rec.bound_price_version == "pv-1"
    assert rec.settings["context_budget"] <= 16000