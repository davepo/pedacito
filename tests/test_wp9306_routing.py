"""WP-9306 workstream A: economy routing contract tests (offline, deterministic).

Covers the frozen ``rank_completion_routes`` / ``wp9306.decision.v1``
contract and the activation/precedence rules from the approved plan §2:
inexpensive-but-failure-prone loses to reliable completion, warm continuation
beats cold switch, reconstruction/escalation reverses nominal price order,
stale/unknown calibration is conservative, deterministic ties, no
oscillation, quality floors/deadlines, explicit pins/custom choices, and
local-only/privacy/consent boundaries with zero hosted sends. No network.
"""
from __future__ import annotations

import json
import sys
from decimal import Decimal
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import cost_router as cr
from pedacito import model_policy as mp
from pedacito.config import Config

NOW = 1_000_000.0
HOSTED = "https://api.acme.test/v1"
HOSTED2 = "https://api.beta.test/v1"
LOCAL = "http://127.0.0.1:1234/v1"


def _route(endpoint=HOSTED, model="m", provider="acme", *,
           pin=0.0, pout=0.0, local=None, pv="2026-12", mv="v1",
           latency=None, categories=frozenset()):
    return mp.Route(provider=provider, endpoint=endpoint, model=model,
                    local=local, price_input_per_mtok=pin,
                    price_output_per_mtok=pout, price_version=pv,
                    model_version=mv, latency_p95_s=latency,
                    allowed_categories=categories)


def _ev(c, f, *, req="0.05", ver="0.02", tools="0.02", writes="0.0",
        storage="0.0", rebuild="0.0", esc=None, cold=True, age=100.0,
        pv="2026-12", mv="v1", dated=True, tier="standard"):
    return cr.RouteCompletionEvidence(
        sample_count=c + f, verified_completions=c, verified_failures=f,
        last_observed_at=NOW - age, calibration_version="cal-v1",
        price_version=pv, model_version=mv, dated_rates=dated,
        cache_state="cold" if cold else "warm", service_tier=tier,
        request_cost_usd=Decimal(req), cache_write_cost_usd=Decimal(writes),
        cache_storage_cost_usd=Decimal(storage),
        reconstruction_cost_usd=Decimal(rebuild),
        verification_cost_usd=Decimal(ver), tool_cost_usd=Decimal(tools),
        escalation_cost_usd=Decimal(esc) if esc is not None else None)


def _ctx(current=None, evidence=None, **kw):
    kw.setdefault("now", NOW)
    if current is not None:
        kw["current_route_key"] = current.key
    kw["evidence"] = dict(evidence or {})
    return cr.EconomyContext(**kw)


# ---------------------------------------------------------------------------
# Frozen contract: wp9306.decision.v1
# ---------------------------------------------------------------------------

def test_decision_schema_and_immutability():
    cheap = _route(model="cheap")
    rel = _route(HOSTED2, "rel", "beta", pin=0.1, pout=0.1)
    d = cr.rank_completion_routes(
        [cheap, rel],
        _ctx(current=cheap, evidence={cheap.key: _ev(2, 8, req="0.01"),
                                      rel.key: _ev(9, 1, req="0.10")}))
    assert d.schema == "wp9306.decision.v1"
    with pytest.raises(Exception):
        d.selected_route_id = "x"          # frozen dataclass
    with pytest.raises(Exception):
        d.reasons += ("x",)


def test_decision_is_deterministic_and_redacted():
    cheap = _route(model="cheap")
    rel = _route(HOSTED2, "rel", "beta", pin=0.1, pout=0.1)
    ctx = _ctx(current=cheap,
               evidence={cheap.key: _ev(2, 8, req="0.01"),
                         rel.key: _ev(9, 1, req="0.10")})
    d1 = cr.rank_completion_routes([cheap, rel], ctx)
    d2 = cr.rank_completion_routes([cheap, rel], ctx)
    assert d1.to_dict() == d2.to_dict()
    blob = json.dumps(d1.to_dict())
    # No credentials, prompts, private paths or raw route keys/endpoints.
    assert HOSTED not in blob and HOSTED2 not in blob
    assert "cheap" not in blob and "api.acme.test" not in blob
    assert d1.selected_route_id == cr.redact_route_id(rel.key)
    assert d1.selected_route_id.startswith("rt_")
    # Stable across processes: same key -> same token.
    assert cr.redact_route_id(cheap.key) == cr.redact_route_id(cheap.key)


def test_decision_roundtrips_through_serialization():
    cheap = _route(model="cheap")
    rel = _route(HOSTED2, "rel", "beta", pin=0.1, pout=0.1)
    d = cr.rank_completion_routes(
        [cheap, rel],
        _ctx(current=cheap, evidence={cheap.key: _ev(2, 8, req="0.01"),
                                      rel.key: _ev(9, 1, req="0.10")}))
    back = cr.WP9306Decision.from_dict(d.to_dict())
    assert back.selected_route_id == d.selected_route_id
    assert back.expected_cost_per_completion_usd \
        == d.expected_cost_per_completion_usd
    assert back.completion_probability == d.completion_probability
    assert [e.to_dict() for e in back.excluded] \
        == [e.to_dict() for e in d.excluded]
    assert back.settlement_authoritative is False


def test_decimal_exactness():
    a = _route(model="a", pin=1.0, pout=1.0)
    b = _route(HOSTED2, "b", "beta", pin=1.0, pout=1.0)
    ev = _ev(5, 5, req="0.1")
    d = cr.rank_completion_routes(
        [a, b], _ctx(current=a, evidence={a.key: ev, b.key: ev}))
    assert isinstance(d.expected_spend_usd, Decimal)
    assert isinstance(d.expected_cost_per_completion_usd, Decimal)
    # 0.14 per attempt, p=0.5, H=3: spend=0.14*(1+0.5+0.25)=0.245;
    # P(complete)=0.875 -> per-completion exactly 0.28.
    assert d.expected_spend_usd == Decimal("0.245")
    assert d.expected_cost_per_completion_usd == Decimal("0.28")


# ---------------------------------------------------------------------------
# Completion-cost ranking semantics (plan §7 routing matrix)
# ---------------------------------------------------------------------------

def test_cheap_failure_prone_loses_to_reliable_completion():
    cheap = _route(model="cheap", pin=0.01, pout=0.02)
    rel = _route(HOSTED2, "rel", "beta", pin=0.08, pout=0.10)
    # cheap: attempt 0.05, p=0.2 -> ~0.25 per verified completion.
    # reliable: attempt 0.14, p=0.9 -> ~0.156 per verified completion.
    d = cr.rank_completion_routes(
        [cheap, rel],
        _ctx(current=cheap, evidence={cheap.key: _ev(2, 8, req="0.01"),
                                      rel.key: _ev(9, 1, req="0.10")}))
    assert d.selected_route.model == "rel"
    assert cr.WP9306_REASON_ADVANTAGE in d.reasons
    assert d.expected_cost_per_completion_usd < Decimal("0.2")


def test_warm_continuation_beats_cold_switch():
    warm = _route(model="warm", pin=0.05, pout=0.06)
    cold = _route(HOSTED2, "cold", "beta", pin=0.02, pout=0.03)
    d = cr.rank_completion_routes(
        [warm, cold],
        _ctx(current=warm, evidence={
            warm.key: _ev(8, 2, req="0.05", ver="0.01", tools="0.01",
                          cold=False),
            cold.key: _ev(9, 1, req="0.02", ver="0.01", tools="0.01",
                          rebuild="0.40")}))
    assert d.selected_route.model == "warm"
    assert cr.WP9306_REASON_KEEP_CURRENT in d.reasons


def test_reconstruction_and_escalation_reverse_nominal_price_order():
    nominal = _route(model="nominal-cheap", pin=0.01, pout=0.01)
    dear = _route(HOSTED2, "dear", "beta", pin=0.09, pout=0.09)
    # nominal-cheap looks cheaper per request but pays a cold reconstruction
    # plus a probability-weighted escalation after the bounded horizon.
    d = cr.rank_completion_routes(
        [nominal, dear],
        _ctx(current=nominal, evidence={
            nominal.key: _ev(6, 4, req="0.01", ver="0.01", tools="0.01",
                             rebuild="1.00", esc="0.50"),
            dear.key: _ev(9, 1, req="0.09", ver="0.01", tools="0.01",
                          cold=False)}))
    assert d.selected_route.model == "dear"


def test_zero_completion_probability_is_nonviable():
    broken = _route(model="broken")
    good = _route(HOSTED2, "good", "beta")
    d = cr.rank_completion_routes(
        [broken, good],
        _ctx(current=broken, evidence={
            broken.key: _ev(0, 5, req="0.01"),
            good.key: _ev(9, 1, req="0.10")}))
    assert d.selected_route.model == "good"
    codes = [c for e in d.excluded if e.route_key == broken.key
             for c in e.reasons]
    assert cr.WP9306_REASON_ZERO_COMPLETION in codes
    assert cr.WP9306_REASON_CURRENT_INFEASIBLE in d.reasons


def test_stale_and_unknown_calibration_is_conservative():
    current = _route(model="current")
    alt = _route(HOSTED2, "alt", "beta")
    # Current route evidence is stale -> retained with uncertainty, never
    # replaced on an unsupported comparison.
    d = cr.rank_completion_routes(
        [current, alt],
        _ctx(current=current, evidence={
            current.key: _ev(9, 1, req="0.10", age=NOW * 0 + 999999.0),
            alt.key: _ev(9, 1, req="0.01")}))
    assert d.selected_route.model == "current"
    assert any("stale" in u for u in d.uncertainty)
    # Unknown evidence for current -> retain configured route + uncertainty.
    d2 = cr.rank_completion_routes(
        [current, alt], _ctx(current=current, evidence={alt.key: _ev(9, 1)}))
    assert d2.selected_route.model == "current"
    assert cr.WP9306_REASON_RETAIN_UNCERTAIN in d2.reasons
    assert d2.uncertainty


def test_stale_version_and_undated_rates_excluded():
    cur = _route(model="cur", pv="2026-12", mv="v1")
    other = _route(HOSTED2, "other", "beta")
    stale_ev = _ev(9, 1, req="0.01", pv="2025-01")
    undated = _ev(9, 1, req="0.01", dated=False)
    d = cr.rank_completion_routes(
        [cur, other], _ctx(current=cur, evidence={
            cur.key: stale_ev, other.key: undated}))
    codes_cur = [c for e in d.excluded if e.route_key == cur.key
                 for c in e.reasons]
    codes_other = [c for e in d.excluded if e.route_key == other.key
                   for c in e.reasons]
    assert cr.WP9306_REASON_PRICE_STALE in codes_cur
    assert cr.WP9306_REASON_RATES_UNDATED in codes_other


def test_deterministic_ties_prefer_current_then_configured_order():
    a = _route(model="a")
    b = _route(HOSTED2, "b", "beta")
    same = _ev(5, 5, req="0.05")
    d = cr.rank_completion_routes(
        [a, b], _ctx(current=b, evidence={a.key: same, b.key: same}))
    assert d.selected_route.model == "b"      # current wins the tie
    assert cr.WP9306_REASON_NO_ADVANTAGE in d.reasons
    d2 = cr.rank_completion_routes(
        [a, b], _ctx(evidence={a.key: same, b.key: same}))
    assert d2.selected_route.model == "a"     # configured order
    d3 = cr.rank_completion_routes(
        [b, a], _ctx(evidence={a.key: same, b.key: same}))
    assert d3.selected_route.model == "b"


def test_no_oscillation_below_defensible_advantage():
    cur = _route(model="cur", pin=0.1, pout=0.1)
    alt = _route(HOSTED2, "alt", "beta", pin=0.1, pout=0.1)
    # alt is ~1% cheaper per completion: below the 2% switch threshold.
    d = cr.rank_completion_routes(
        [cur, alt],
        _ctx(current=cur, evidence={
            cur.key: _ev(9, 1, req="0.100"),
            alt.key: _ev(9, 1, req="0.099")}))
    assert d.selected_route.model == "cur"
    assert cr.WP9306_REASON_NO_ADVANTAGE in d.reasons
    assert d.projected_savings_usd is None


def test_insufficient_samples_block_comparison():
    cur = _route(model="cur")
    alt = _route(HOSTED2, "alt", "beta")
    d = cr.rank_completion_routes(
        [cur, alt],
        _ctx(current=cur, policy=cr.EconomyPolicy(min_samples=5),
             evidence={cur.key: _ev(2, 1, req="0.10"),
                       alt.key: _ev(2, 1, req="0.01")}))
    assert d.selected_route.model == "cur"
    assert cr.WP9306_REASON_RETAIN_UNCERTAIN in d.reasons


def test_quality_floor_and_deadline_exclusions():
    slow = _route(model="slow", latency=120.0)
    fast = _route(HOSTED2, "fast", "beta", latency=5.0)
    d = cr.rank_completion_routes(
        [slow, fast],
        _ctx(current=fast, remaining_deadline_s=60.0,
             evidence={slow.key: _ev(9, 1, req="0.01"),
                       fast.key: _ev(9, 1, req="0.10")}))
    codes = [c for e in d.excluded if e.route_key == slow.key
             for c in e.reasons]
    assert cr.WP9306_REASON_DEADLINE in codes
    assert d.selected_route.model == "fast"

    floor = _route(model="floor")
    good = _route(HOSTED2, "good", "beta")
    d2 = cr.rank_completion_routes(
        [floor, good],
        _ctx(current=good,
             policy=cr.EconomyPolicy(
                 min_completion_rate=Decimal("0.5")),
             evidence={floor.key: _ev(2, 8, req="0.01"),
                       good.key: _ev(9, 1, req="0.10")}))
    codes2 = [c for e in d2.excluded if e.route_key == floor.key
              for c in e.reasons]
    assert cr.WP9306_REASON_QUALITY_FLOOR in codes2


def test_max_liability_and_spend_cap_exclude():
    pricey = _route(model="pricey")
    safe = _route(HOSTED2, "safe", "beta")
    d = cr.rank_completion_routes(
        [pricey, safe],
        _ctx(current=safe, policy=cr.EconomyPolicy(
            max_attempts=12, max_liability_usd=Decimal("0.50")),
            evidence={pricey.key: _ev(9, 1, req="1.00"),
                      safe.key: _ev(9, 1, req="0.01")}))
    codes = [c for e in d.excluded if e.route_key == pricey.key
             for c in e.reasons]
    assert cr.WP9306_REASON_LIABILITY in codes

    d2 = cr.rank_completion_routes(
        [pricey, safe],
        _ctx(current=safe, spent_usd=Decimal("9.0"),
             spend_cap_usd=Decimal("10.0"),
             policy=cr.EconomyPolicy(max_attempts=12),
             evidence={pricey.key: _ev(9, 1, req="1.00"),
                       safe.key: _ev(9, 1, req="0.01")}))
    codes2 = [c for e in d2.excluded if e.route_key == pricey.key
              for c in e.reasons]
    assert cr.WP9306_REASON_SPEND_CAP in codes2


def test_sunk_spend_reported_but_never_recharged_forward():
    cur = _route(model="cur")
    alt = _route(HOSTED2, "alt", "beta")
    ev = _ev(9, 1, req="0.05")
    d_no_sunk = cr.rank_completion_routes(
        [cur, alt], _ctx(current=cur, evidence={cur.key: ev, alt.key: ev}))
    d_sunk = cr.rank_completion_routes(
        [cur, alt], _ctx(current=cur, spent_usd=Decimal("7.50"),
                         evidence={cur.key: ev, alt.key: ev}))
    assert d_sunk.sunk_spend_usd == Decimal("7.50")
    # Forward comparison is identical: sunk spend is not double-charged.
    assert d_sunk.expected_spend_usd == d_no_sunk.expected_spend_usd
    assert d_sunk.expected_cost_per_completion_usd \
        == d_no_sunk.expected_cost_per_completion_usd


def test_local_and_flat_rate_outside_metered_comparison():
    loc = _route(LOCAL, "local-7b", "local", local=True)
    hosted = _route(model="hosted")
    d = cr.rank_completion_routes(
        [loc, hosted],
        _ctx(current=hosted, evidence={hosted.key: _ev(9, 1, req="0.01")}))
    # Local sits outside the hosted metered comparison: an evidenced hosted
    # current route is never swapped for it, and no hosted hop is added.
    assert d.selected_route.local is False
    assert d.selected_route.model == "hosted"
    codes = [c for e in d.excluded if e.route_key == loc.key
             for c in e.reasons]
    assert cr.WP9306_REASON_LOCAL in codes
    # With no viable hosted candidate, the eligible local route is the
    # fallback (zero egress), never an invented hosted savings.
    d2 = cr.rank_completion_routes(
        [loc, hosted],
        _ctx(current=hosted, evidence={hosted.key: _ev(0, 5, req="0.01")}))
    assert d2.selected_route.local is True

    flat = _route(model="flat")
    other = _route(HOSTED2, "other", "beta")
    d3 = cr.rank_completion_routes(
        [flat, other],
        _ctx(current=flat, flat_rate_keys=frozenset({flat.key}),
             evidence={flat.key: _ev(9, 1, req="0.01"),
                       other.key: _ev(9, 1, req="0.001")}))
    assert d3.selected_route.model == "flat"
    assert cr.WP9306_REASON_FLAT_RATE in d3.reasons


def test_no_eligible_route_denies_with_stable_codes():
    only = _route(model="only")
    # 5 verified failures meet the sample policy: zero completion is a
    # definitive nonviable verdict, not mere uncertainty.
    d = cr.rank_completion_routes(
        [only], _ctx(current=only, evidence={only.key: _ev(0, 5)}))
    assert d.selected_route is None
    assert cr.WP9306_REASON_ZERO_COMPLETION in d.reasons
    assert "pause/refuse" in d.explanation
    # Below the sample policy the same route is retained conservatively.
    d2 = cr.rank_completion_routes(
        [only], _ctx(current=only, evidence={only.key: _ev(0, 4)}))
    assert d2.selected_route.model == "only"
    assert cr.WP9306_REASON_RETAIN_UNCERTAIN in d2.reasons


# ---------------------------------------------------------------------------
# Activation and precedence through resolve_route / resolve_cfg_route
# ---------------------------------------------------------------------------

def _policy_cfg(tmp_path, **kw):
    cfg = Config()
    cfg.base_url = HOSTED
    cfg.model = "cheap"
    cfg.provider = "acme"
    cfg.active_profile = "cheap"
    cfg.log_events = False
    cfg._model_policy_store = mp.CapabilityStore(
        tmp_path / "cap_store.json")
    cfg.profiles = {
        "cheap": {"base_url": HOSTED, "model": "cheap", "provider": "acme",
                  "price_input_per_mtok": 0.1,
                  "price_output_per_mtok": 0.2, "tier": "hosted"},
        "good": {"base_url": HOSTED2, "model": "good", "provider": "beta",
                 "price_input_per_mtok": 5.0,
                 "price_output_per_mtok": 15.0, "tier": "hosted"},
        "local": {"base_url": LOCAL, "model": "local-7b",
                  "provider": "local"},
    }
    for key, value in kw.items():
        setattr(cfg, key, value)
    return cfg


def test_unset_mode_preserves_legacy(tmp_path):
    cfg = _policy_cfg(tmp_path)
    res = mp.resolve_cfg_route(cfg)
    assert res.configured is False
    assert res.economy_decision is None


def test_economy_mode_without_settings_keeps_legacy_price_ranking(tmp_path):
    cfg = _policy_cfg(tmp_path, model_policy_mode="economy")
    res = mp.resolve_cfg_route(cfg, expected_input_tokens=100,
                               expected_output_tokens=50)
    assert res.configured is True
    assert res.economy_decision is None          # legacy path untouched
    assert res.route is not None                 # legacy ranking still runs


def test_economy_settings_activate_wp9306_ranking(tmp_path):
    cfg = _policy_cfg(tmp_path, model_policy_mode="economy")
    cfg.profiles["cheap"]["economy"] = {"min_samples": 3}
    cfg._economy_evidence = {
        cfg.profiles["cheap"]["base_url"] + "|" + "cheap":
            {"sample_count": 10, "verified_completions": 9,
             "verified_failures": 1, "last_observed_at": NOW,
             "price_version": "", "model_version": "", "dated_rates": True,
             "request_cost_usd": "0.01", "verification_cost_usd": "0.02"},
        HOSTED2 + "|good": {"sample_count": 10, "verified_completions": 9,
                            "verified_failures": 1, "last_observed_at": NOW,
                            "price_version": "", "model_version": "",
                            "dated_rates": True, "request_cost_usd": "0.10",
                            "verification_cost_usd": "0.02"},
    }
    res = mp.resolve_cfg_route(cfg, expected_input_tokens=100,
                               expected_output_tokens=50, now=NOW)
    assert res.economy_decision is not None
    assert res.economy_decision.schema == "wp9306.decision.v1"
    # cheap: attempt 0.03, p=0.9 -> ~0.033 per verified completion vs good
    # ~0.133: the current route stays (no defensible advantage).
    assert res.route.model == "cheap"
    assert "wp9306_economy_selected" in res.decision.reasons


def test_cost_optimization_off_disables_economy_ranking(tmp_path):
    cfg = _policy_cfg(tmp_path, model_policy_mode="economy",
                      cost_optimization="off")
    cfg.profiles["cheap"]["economy"] = {"min_samples": 3}
    res = mp.resolve_cfg_route(cfg, now=NOW)
    assert res.economy_decision is None          # explicit disable


def test_explicit_pin_wins_over_economy_comparison(tmp_path):
    cfg = _policy_cfg(tmp_path, model_policy_mode="economy",
                      model_policy_pin="good")
    cfg.profiles["cheap"]["economy"] = {"min_samples": 3}
    res = mp.resolve_cfg_route(cfg, now=NOW)
    assert res.route.model == "good"
    assert "explicit_pin" in res.decision.reasons
    assert res.economy_decision is None          # pin bypasses ranking


def test_local_only_refuses_hosted_economy_candidates(tmp_path):
    cfg = _policy_cfg(tmp_path, model_policy_mode="economy",
                      local_only=True)
    cfg.profiles["cheap"]["economy"] = {"min_samples": 3}
    cfg._economy_evidence = {}
    res = mp.resolve_cfg_route(cfg, now=NOW)
    # Only the local profile survives; no hosted route may be selected.
    assert res.route is None or res.route.local
    if not res.decision.allowed:
        assert "local_only" in res.decision.reasons


def test_privacy_lock_fails_closed_on_unknown_categories(tmp_path):
    cfg = _policy_cfg(tmp_path, model_policy_mode="economy")
    cfg.profiles["cheap"]["economy"] = {"min_samples": 3}
    constraints = mp.PolicyConstraints(privacy_locked=frozenset({"private"}))
    dec = mp.resolve_route("economy", routes=[
        mp.Route(provider="acme", endpoint=HOSTED, model="cheap",
                 price_input_per_mtok=0.1, price_output_per_mtok=0.2),
    ], constraints=constraints, now=NOW)
    assert not dec.allowed
    assert "privacy_unknown" in dec.reasons


def test_hybrid_consent_revocation_blocks_economy_hosted_hop(tmp_path):
    cfg = _policy_cfg(tmp_path, model_policy_mode="hybrid",
                      hybrid_consent=True, hybrid_consent_revoked=True)
    # Hosted-only session: with consent revoked the hosted hop is refused
    # and nothing is sent. (With an eligible local profile, hybrid would
    # default local -- hosted assistance is never silent.)
    cfg.profiles.pop("local")
    res = mp.resolve_cfg_route(cfg, now=NOW)
    assert res.route is None
    assert "consent_revoked" in res.decision.reasons


def test_validate_economy_settings_fail_closed(tmp_path):
    with pytest.raises(mp.ModelPolicyError):
        mp.validate_economy_settings({"unknown_key": 1})
    with pytest.raises(mp.ModelPolicyError):
        mp.validate_economy_settings({"max_attempts": "three"})
    with pytest.raises(mp.ModelPolicyError):
        mp.validate_economy_settings({"min_switch_advantage": 5})
    with pytest.raises(mp.ModelPolicyError):
        mp.validate_economy_settings("not-a-table")
    ok = mp.validate_economy_settings(
        {"max_attempts": 2, "min_samples": 4,
         "restriction_ids": ["r1"]})
    assert ok.max_attempts == 2 and ok.min_samples == 4
    assert ok.restriction_ids == ("r1",)


def test_policy_signature_covers_economy_fields(tmp_path):
    cfg = _policy_cfg(tmp_path, model_policy_mode="economy")
    base = mp.policy_signature(cfg)
    cfg.profiles["cheap"]["economy"] = {"min_samples": 3}
    assert mp.policy_signature(cfg) != base
    cfg.cost_optimization = "off"
    assert mp.policy_signature(cfg) != base
    cfg._economy_evidence_revision = "rev-2"
    assert mp.policy_signature(cfg) != base
    # Any economy-affecting mutation invalidates the cached signature.
    cfg3 = _policy_cfg(tmp_path)
    sig3 = mp.policy_signature(cfg3)
    cfg3.economy_settings = {"max_attempts": 2}
    assert mp.policy_signature(cfg3) != sig3
    cfg3.model_policy_mode = "economy"
    assert mp.policy_signature(cfg3) != sig3