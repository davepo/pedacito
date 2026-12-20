"""WP-9306 Repair 1 (workstream A core): regressions for the independent
initial acceptance gate findings WP9306-F03, F04, F05, F06, F07 and F09
(gate FAIL @ 1986e6872fb25ae71d3d59dc77781145e0be142d).

Each test reproduces the gate's original evidence and pins the repaired
behavior. Offline and deterministic only: loopback/isolated fixtures, no
network, no paid probes. No self-certification -- independent repair
verification on the repair diff remains required.
"""
from __future__ import annotations

import sys
from decimal import Decimal
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import billing
from pedacito import budget_completion
from pedacito import cost_router as cr
from pedacito import model_policy as mp
from pedacito import provider_cache_policy as pcp
from pedacito import session_ctx as scx
from pedacito.config import Config

NOW = 1_000_000.0
HOSTED = "https://api.acme.test/v1"
HOSTED2 = "https://api.beta.test/v1"
LOCAL = "http://127.0.0.1:1234/v1"


def _route(endpoint=HOSTED, model="m", provider="acme", *,
           pin=0.0, pout=0.0, local=None, pv="2026-12", mv="v1",
           latency=None):
    return mp.Route(provider=provider, endpoint=endpoint, model=model,
                    local=local, price_input_per_mtok=pin,
                    price_output_per_mtok=pout, price_version=pv,
                    model_version=mv, latency_p95_s=latency)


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


def _single_hosted_cfg(tmp_path, **kw):
    """One hosted profile only (no local fallback) for cap-exclusion tests."""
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
    }
    for key, value in kw.items():
        setattr(cfg, key, value)
    return cfg


# ---------------------------------------------------------------------------
# WP9306-F03 [High]: batch/async evidence must never yield tier_recommendation
# "batch" or claim synchronous batch savings without a qualified adapter.
# ---------------------------------------------------------------------------

def test_batch_evidence_never_recommends_batch_tier():
    # Gate reproduction: RouteCompletionEvidence(service_tier="batch",
    # request_cost_usd=0.10) into rank_completion_routes.
    route = _route(model="batchy")
    ev = _ev(5, 5, req="0.10", tier="batch")
    d = cr.rank_completion_routes([route],
                                  _ctx(current=route,
                                       evidence={route.key: ev}))
    # Never "batch"; the authorized synchronous alternative applies and the
    # decision emits the frozen batch_unavailable code.
    assert d.tier_recommendation != "batch"
    assert d.tier_recommendation == "standard"
    assert cr.WP9306_REASON_BATCH in d.reasons
    assert cr.WP9306_REASON_BATCH == "batch_unavailable" == pcp.BATCH_UNAVAILABLE
    # The route itself stays selectable (authorized synchronous alternative).
    assert d.selected_route is route
    assert d.settlement_authoritative is False


def test_async_evidence_treated_identically():
    route = _route(model="asyncy")
    for tier in ("async", "asynchronous"):
        d = cr.rank_completion_routes(
            [route], _ctx(current=route,
                          evidence={route.key: _ev(5, 5, req="0.10",
                                                   tier=tier)}))
        assert d.tier_recommendation != tier
        assert d.tier_recommendation == "standard"
        assert cr.WP9306_REASON_BATCH in d.reasons


def test_qualified_async_adapter_is_the_only_batch_path(monkeypatch):
    # The wiring is live, not hardcoded: only a registered qualified async
    # adapter can unlock a batch recommendation (frozen accounting boundary).
    route = _route(model="batchy")
    ev = _ev(5, 5, req="0.10", tier="batch")
    monkeypatch.setattr(pcp, "QUALIFIED_ASYNC_BATCH_ADAPTER", object())
    d = cr.rank_completion_routes([route],
                                  _ctx(current=route,
                                       evidence={route.key: ev}))
    assert d.tier_recommendation == "batch"
    assert cr.WP9306_REASON_BATCH not in d.reasons
    monkeypatch.setattr(pcp, "QUALIFIED_ASYNC_BATCH_ADAPTER", None)
    d2 = cr.rank_completion_routes([route],
                                   _ctx(current=route,
                                        evidence={route.key: ev}))
    assert d2.tier_recommendation == "standard"
    assert cr.WP9306_REASON_BATCH in d2.reasons


def test_standard_and_unverified_tiers_stay_conservative():
    route = _route(model="std")
    d = cr.rank_completion_routes([route], _ctx(
        current=route, evidence={route.key: _ev(5, 0, req="0.10")}))
    assert d.tier_recommendation == "standard"
    assert cr.WP9306_REASON_BATCH not in d.reasons
    # flex without a documented capability record falls back to the
    # conservative synchronous standard through the frozen boundary.
    d2 = cr.rank_completion_routes([route], _ctx(
        current=route, evidence={route.key: _ev(5, 0, req="0.10",
                                                 tier="flex")}))
    assert d2.tier_recommendation == "standard"
    assert cr.WP9306_REASON_BATCH not in d2.reasons


# ---------------------------------------------------------------------------
# WP9306-F04 [High]: economy_context_from_cfg must pass spend_cap_usd from
# cfg.max_cost so multi-attempt expected spend is capped.
# ---------------------------------------------------------------------------

def _f04_cfg(tmp_path, max_cost):
    cfg = _single_hosted_cfg(tmp_path, model_policy_mode="economy",
                             max_cost=max_cost)
    cfg.profiles["cheap"]["economy"] = {
        "enabled": True, "max_attempts": 3, "min_samples": 5}
    # p=0.5, request $0.40 -> bounded-horizon expected spend $0.70
    cfg._economy_evidence = {
        HOSTED + "|cheap": {
            "sample_count": 10, "verified_completions": 5,
            "verified_failures": 5, "last_observed_at": NOW,
            "dated_rates": True, "request_cost_usd": "0.40",
            "price_version": "", "model_version": ""},
    }
    return cfg


def test_spend_cap_populated_from_cfg_max_cost(tmp_path):
    cfg = _f04_cfg(tmp_path, 0.50)
    routes, _pk, _stale = mp.routes_from_cfg(cfg)
    ctx = mp.economy_context_from_cfg(cfg, routes=routes,
                                      current_route=routes[0], now=NOW)
    assert ctx is not None
    # Gate evidence: economy_context_from_cfg(...).spend_cap_usd is None
    # (before repair); now the exact configured cap is carried.
    assert ctx.spend_cap_usd == Decimal("0.5")
    # No cap configured -> no cap carried (legacy behavior untouched).
    cfg0 = _f04_cfg(tmp_path, 0)
    routes0, _pk0, _st0 = mp.routes_from_cfg(cfg0)
    ctx0 = mp.economy_context_from_cfg(cfg0, routes=routes0,
                                       current_route=routes0[0], now=NOW)
    assert ctx0.spend_cap_usd is None


def test_multi_attempt_expected_spend_excluded_by_cap(tmp_path):
    # Gate reproduction: max_cost .50 / p=.5 / request .40 -> expected .70.
    # The single-request estimate ($0.40) passes the WP-9618 upstream cap,
    # but spent + expected ($0.70) exceeds the $0.50 cap: the candidate is
    # excluded with spend_cap and, being the only route, the decision
    # fails closed instead of allowing dispatch.
    cfg = _f04_cfg(tmp_path, 0.50)
    res = mp.resolve_cfg_route(cfg, expected_input_tokens=100,
                               expected_output_tokens=50,
                               spent_usd=0.0, now=NOW)
    assert res.configured is True
    assert res.decision is not None
    assert res.decision.allowed is False
    assert "spend_cap" in res.decision.reasons
    assert res.route is None
    # Control: a cap that covers the multi-attempt spend keeps the route.
    cfg_hi = _f04_cfg(tmp_path, 1.00)
    res_hi = mp.resolve_cfg_route(cfg_hi, expected_input_tokens=100,
                                  expected_output_tokens=50,
                                  spent_usd=0.0, now=NOW)
    assert res_hi.decision.allowed is True
    assert "spend_cap" not in res_hi.decision.reasons
    # Control: no cap at all -> legacy unlimited behavior.
    cfg_no = _f04_cfg(tmp_path, 0)
    res_no = mp.resolve_cfg_route(cfg_no, expected_input_tokens=100,
                                  expected_output_tokens=50,
                                  spent_usd=0.0, now=NOW)
    assert res_no.decision.allowed is True


# ---------------------------------------------------------------------------
# WP9306-F05 [High]: an unresolved non-empty pin must fail closed instead of
# falling through to economy ranking.
# ---------------------------------------------------------------------------

def test_unresolved_explicit_pin_fails_closed(tmp_path):
    # Gate reproduction: economy mode + nonexistent pin silently fell
    # through to rank_completion_routes and allowed dispatch.
    cfg = _policy_cfg(tmp_path, model_policy_mode="economy",
                      model_policy_pin="nonexistent-pinned-profile")
    cfg.profiles["cheap"]["economy"] = {"min_samples": 3}
    res = mp.resolve_cfg_route(cfg, now=NOW)
    assert res.configured is True
    assert res.decision is not None
    assert res.decision.allowed is False
    assert "explicit_pin_unavailable" in res.decision.reasons
    assert res.route is None
    assert res.economy_decision is None
    # Without the bad pin the same config resolves (economy retain-current).
    cfg_ok = _policy_cfg(tmp_path, model_policy_mode="economy")
    cfg_ok.profiles["cheap"]["economy"] = {"min_samples": 3}
    res_ok = mp.resolve_cfg_route(cfg_ok, now=NOW)
    assert res_ok.decision.allowed is True


def test_resolvable_pin_still_wins(tmp_path):
    # No regression for pins that DO resolve: explicit pin beats economy.
    cfg = _policy_cfg(tmp_path, model_policy_mode="economy",
                      model_policy_pin="good")
    cfg.profiles["cheap"]["economy"] = {"min_samples": 3}
    res = mp.resolve_cfg_route(cfg, now=NOW)
    assert res.decision.allowed is True
    assert res.route.model == "good"
    assert "explicit_pin" in res.decision.reasons
    # An empty pin keeps the legacy fallthrough (no denial).
    cfg_empty = _policy_cfg(tmp_path, model_policy_mode="economy",
                            model_policy_pin="")
    cfg_empty.profiles["cheap"]["economy"] = {"min_samples": 3}
    res_empty = mp.resolve_cfg_route(cfg_empty, now=NOW)
    assert res_empty.decision.allowed is True


# ---------------------------------------------------------------------------
# WP9306-F06 [High]: planner admission must share the provider-attempt budget
# (check attempts_used, increment both counters atomically under the lock).
# ---------------------------------------------------------------------------

def test_planner_refused_when_attempt_budget_exhausted():
    # Gate reproduction: 2 requests consumed (max=2); planner was admitted
    # anyway (2x combined budget).
    state = scx.EconomyExecutionState(
        root_id="root-repair1",
        limits=scx.EconomyExecutionLimits(max_provider_attempts=2))
    assert state.admit(scx.ECONOMY_ADMISSION_REQUEST)
    assert state.admit(scx.ECONOMY_ADMISSION_REQUEST)
    assert not state.admit(scx.ECONOMY_ADMISSION_REQUEST)
    assert not state.admit(scx.ECONOMY_ADMISSION_PLANNER)
    assert state.attempts_used == 2
    assert state.planner_calls == 0          # refused admission consumed none


def test_planner_consumes_shared_attempt_budget():
    state = scx.EconomyExecutionState(
        root_id="root-repair1",
        limits=scx.EconomyExecutionLimits(max_provider_attempts=3))
    assert state.admit(scx.ECONOMY_ADMISSION_REQUEST)      # attempts_used=1
    assert state.admit(scx.ECONOMY_ADMISSION_PLANNER)      # shares the bound
    assert state.attempts_used == 2
    assert state.planner_calls == 1
    assert state.admit(scx.ECONOMY_ADMISSION_REQUEST)      # attempts_used=3
    assert not state.admit(scx.ECONOMY_ADMISSION_REQUEST)
    assert not state.admit(scx.ECONOMY_ADMISSION_PLANNER)
    assert state.attempts_used == 3
    assert state.planner_calls == 1


def test_remaining_limits_accurate_after_planner_admission():
    # The production remaining-limits report derives from attempts_used; a
    # planner call must therefore be visible there.
    from pedacito.tools import navigation as nav
    state = scx.EconomyExecutionState(
        root_id="root-repair1",
        limits=scx.EconomyExecutionLimits(max_provider_attempts=2))
    assert state.admit(scx.ECONOMY_ADMISSION_REQUEST)
    assert state.admit(scx.ECONOMY_ADMISSION_PLANNER)
    record = nav.EconomyFailureLog().redacted_record(state)
    assert record["remaining_limits"]["provider_attempts"] == 0
    assert record["counters"]["attempts_used"] == 2
    assert record["counters"]["planner_calls"] == 1


# ---------------------------------------------------------------------------
# WP9306-F07 [High]: composed controller+ledger reservation -- journal write
# failure must release the ledger hold (no orphan) and the unsupported-
# callback refusal must never persist a stale pending intent.
# ---------------------------------------------------------------------------

def _budget_fixture(tmp_path, name):
    cfg = Config()
    cfg.base_url = HOSTED
    cfg.model = "m1"
    cfg.provider = "acme"
    cfg.active_profile = "main"
    cfg.log_events = False
    cfg.price_input_per_mtok = 1.0
    cfg.price_output_per_mtok = 0.0
    cfg.sources["price_input_per_mtok"] = "test"
    cfg.sources["price_output_per_mtok"] = "test"
    cfg.profiles = {"main": {"base_url": HOSTED, "model": "m1",
                             "provider": "acme", "tier": "hosted"}}
    ledger = billing.create_task_ledger(
        f"task_{name}", max_cost_usd=0.0, strict=False,
        ledger_path=tmp_path / f"{name}.json", project_id="proj_wp9306")
    quote = billing.quote_attempt(
        cfg, payload={"model": cfg.model,
                      "messages": [{"role": "user", "content": "x"}]},
        max_tokens=10, wire_model=cfg.model)
    ctrl = budget_completion.BudgetCompletionController(
        ledger, total_usd=Decimal("10"), implementation_usd=Decimal("7"),
        verification_usd=Decimal("2"), recovery_usd=Decimal("1"),
        state_path=tmp_path / f"{name}_completion.json")
    return ledger, quote, ctrl


def test_journal_write_failure_releases_ledger_hold(tmp_path, monkeypatch):
    # Gate reproduction: OSError on the post-ledger controller journal write
    # left an orphan active reservation in the ledger (release_unbilled was
    # never called because the durable write happened after reserve()
    # returned). The ownership write now lives inside the rollback-protected
    # region.
    ledger, quote, ctrl = _budget_fixture(tmp_path, "repair1_journal")
    state = {"armed": False, "fired": False, "rids": []}
    real_reserve = ledger.reserve

    def _reserve_then_arm(q, *, now=None, routing_check=None,
                          routing_update=None):
        rid = real_reserve(q, now=now, routing_check=routing_check,
                           routing_update=routing_update)
        state["rids"].append(str(rid))
        state["armed"] = True        # the next journal write fails (once)
        return rid

    monkeypatch.setattr(ledger, "reserve", _reserve_then_arm)
    real_save = ctrl._save_state_unlocked

    def _save(journal):
        if state["armed"] and not state["fired"]:
            state["fired"] = True
            raise OSError("simulated controller journal write failure")
        real_save(journal)

    monkeypatch.setattr(ctrl, "_save_state_unlocked", _save)
    with pytest.raises(OSError):
        ctrl.reserve(quote, "implementation", "worker", None,
                     routing_check=lambda s: None)
    assert state["fired"] and state["rids"]
    # Zero orphan active reservations: the hold was released.
    with ledger._locked_state(mutate=False) as lstate:
        assert not (lstate.get("active_reservations") or {})
        released = [e for e in (lstate.get("entries") or ())
                    if isinstance(e, dict)
                    and e.get("reservation_id") in state["rids"]
                    and e.get("status") == "released_unbilled"]
        assert released, "ledger hold must be released, never orphaned"
    # Controller journal: no stale pending intent, no reservation record.
    persisted = ctrl._read_state_unlocked() or {}
    assert not (persisted.get("pending_reservations") or {})
    assert not (persisted.get("reservations") or {})


def test_unsupported_callback_refusal_leaves_no_stale_pending(
        tmp_path, monkeypatch):
    # Gate reproduction: the routing_callback_unsupported refusal persisted
    # a stale pending_reservations[nonce]. The callback check now happens
    # BEFORE the pending intent is journaled.
    ledger, quote, ctrl = _budget_fixture(tmp_path, "repair1_callback")
    real_reserve = ledger.reserve

    def _legacy_reserve(q, *, now=None):
        """A ledger surface that cannot carry WP-9621 callbacks."""
        return real_reserve(q, now=now)

    monkeypatch.setattr(ledger, "reserve", _legacy_reserve)
    with pytest.raises(Exception) as ei:
        ctrl.reserve(quote, "implementation", "worker", None,
                     routing_check=lambda s: None)
    assert getattr(ei.value, "reason_code", "") \
        == "routing_callback_unsupported"
    # Refused before egress AND before any pending intent: zero holds,
    # zero stale pending entries on disk.
    with ledger._locked_state(mutate=False) as lstate:
        assert not (lstate.get("active_reservations") or {})
        assert not (lstate.get("entries") or ())
    persisted = ctrl._read_state_unlocked() or {}
    assert not (persisted.get("pending_reservations") or {})
    assert not (persisted.get("reservations") or {})


def test_composed_reserve_unchanged_when_journal_writes_succeed(tmp_path):
    # Happy path regression: exactly one reservation across controller +
    # ledger, pending intent cleaned up.
    ledger, quote, ctrl = _budget_fixture(tmp_path, "repair1_happy")
    rid = ctrl.reserve(quote, "implementation", "worker", None,
                       routing_check=lambda s: None)
    assert rid
    with ledger._locked_state(mutate=False) as lstate:
        assert str(rid) in (lstate.get("active_reservations") or {})
    persisted = ctrl._read_state_unlocked() or {}
    assert not (persisted.get("pending_reservations") or {})
    assert str(rid) in (persisted.get("reservations") or {})


# ---------------------------------------------------------------------------
# WP9306-F09 [Medium]: exact Decimal boundary for min_switch_advantage.
# ---------------------------------------------------------------------------

def test_exact_boundary_advantage_switches_deterministically():
    # Gate reproduction: current $1.00 vs candidate $0.98 (exact 2%
    # advantage). Decimal(float) noise (0.020000000000000000416...) broke
    # the boundary and wrongly kept the current route.
    cur = _route(model="cur")
    cand = _route(HOSTED2, "cand", "beta")
    ctx = _ctx(current=cur, evidence={
        cur.key: _ev(5, 0, req="1.00", ver="0", tools="0"),
        cand.key: _ev(5, 0, req="0.98", ver="0", tools="0")})
    d = cr.rank_completion_routes([cur, cand], ctx)
    assert d.selected_route is cand
    assert cr.WP9306_REASON_ADVANTAGE in d.reasons
    assert cr.WP9306_REASON_NO_ADVANTAGE not in d.reasons


def test_below_boundary_keeps_current():
    # Control: 1.9% advantage stays below the 2% floor (no oscillation).
    cur = _route(model="cur")
    cand = _route(HOSTED2, "cand", "beta")
    ctx = _ctx(current=cur, evidence={
        cur.key: _ev(5, 0, req="1.00", ver="0", tools="0"),
        cand.key: _ev(5, 0, req="0.981", ver="0", tools="0")})
    d = cr.rank_completion_routes([cur, cand], ctx)
    assert d.selected_route is cur
    assert cr.WP9306_REASON_NO_ADVANTAGE in d.reasons
    assert cr.WP9306_REASON_KEEP_CURRENT in d.reasons


def test_min_switch_advantage_exact_conversion():
    # The boundary conversion is exact for float and Decimal inputs; a raw
    # Decimal(float) is the binary-noise source the repair removes.
    policy = cr.EconomyPolicy(min_switch_advantage=0.02)
    adv = cr._dec(policy.min_switch_advantage)
    assert adv == Decimal("0.02")
    assert Decimal(0.02) != Decimal("0.02")
    p2 = cr.EconomyPolicy(min_switch_advantage=Decimal("0.025"))
    assert cr._dec(p2.min_switch_advantage) == Decimal("0.025")