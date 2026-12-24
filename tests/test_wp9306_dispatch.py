"""WP-9306 workstream A: dispatch/persistence tests (offline, deterministic).

Covers the decision binding in ``LLMClient._bind_request``, revalidation
before ``_dispatch_post`` (route/credential/economy drift fail closed),
retry recomputation, the WP-9621 cutover boundary under economy mode
(stage-locked), the mandatory cutover fixture (269,999/270,000/270,001
assembled tokens and $9.99/$10.00/$10.01 settled spend) with economy
on/off preserving identical stage semantics, protected-budget
controller+ledger composition and concurrent holds. Loopback/simulated
fixtures only; no network, no paid probes.
"""
from __future__ import annotations

import sys
import time
from decimal import Decimal
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import billing
from pedacito import model_policy as mp
from pedacito import session_cutover as sc
from pedacito.config import Config
from pedacito.llm import LLMClient

HOSTED = "https://api.acme.test/v1"
HOSTED2 = "https://api.beta.test/v1"
HOSTED3 = "https://api.gamma.test/v1"
NOW = 1_000_000.0


def _cfg(tmp_path, **kw):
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
    }
    for key, value in kw.items():
        setattr(cfg, key, value)
    return cfg


def _economy_cfg(tmp_path, *, evidence=None, **kw):
    cfg = _cfg(tmp_path, model_policy_mode="economy", **kw)
    cfg.profiles["cheap"]["economy"] = {"min_samples": 3}
    cfg._economy_evidence = dict(evidence or {})
    return cfg


# ---------------------------------------------------------------------------
# Decision binding + revalidation
# ---------------------------------------------------------------------------

def test_bind_request_captures_economy_decision(tmp_path):
    cfg = _economy_cfg(tmp_path)
    client = LLMClient(cfg)
    client._request_local.binding = dict(vars(client))  # transport scope
    res = client._bind_request(100, 50)
    assert res is not None
    binding = client._request_local.binding
    assert "economy_decision" in binding
    decision = binding["economy_decision"]
    assert decision is not None
    assert decision.schema == "wp9306.decision.v1"
    # No secrets in the bound record.
    blob = repr(decision.to_dict())
    assert "api_key" not in blob


def test_policy_mutation_during_binding_fails_closed(tmp_path):
    cfg = _economy_cfg(tmp_path)
    client = LLMClient(cfg)
    client._request_local.binding = dict(vars(client))
    client._bind_request(100, 50)
    cfg.profiles["cheap"]["economy"]["min_samples"] = 9
    with pytest.raises(mp.ModelPolicyError):
        client._validate_dispatch({})


def test_route_drift_before_dispatch_fails_closed(tmp_path):
    # Economy evidence currently favors switching to "good".
    fresh = time.time()
    ev_cheap = {"sample_count": 10, "verified_completions": 2,
                "verified_failures": 8, "last_observed_at": fresh,
                "dated_rates": True, "request_cost_usd": "0.01",
                "verification_cost_usd": "0.02"}
    ev_good = {"sample_count": 10, "verified_completions": 9,
               "verified_failures": 1, "last_observed_at": fresh,
               "dated_rates": True, "request_cost_usd": "0.10",
               "verification_cost_usd": "0.02"}
    cfg = _economy_cfg(tmp_path, evidence={
        f"{HOSTED}|cheap": ev_cheap, f"{HOSTED2}|good": ev_good})
    client = LLMClient(cfg)
    client._request_local.binding = dict(vars(client))
    res = client._bind_request(100, 50)
    assert res.route.model == "good"      # switched on defensible advantage
    # Flip the evidence so "cheap" would win again: the already-bound request
    # must never be retargeted.
    cfg._economy_evidence = {
        f"{HOSTED}|cheap": ev_good, f"{HOSTED2}|good": ev_cheap}
    with pytest.raises(mp.ModelPolicyError):
        client._validate_dispatch({})


def test_retry_recomputes_decision(tmp_path):
    cfg = _economy_cfg(tmp_path)
    client = LLMClient(cfg)
    client._request_local.binding = dict(vars(client))
    res1 = client._bind_request(100, 50)
    # A new attempt rebinds from scratch (recompute per retry).
    client._request_local.binding = dict(vars(client))
    res2 = client._bind_request(100, 50)
    assert res2 is not None
    assert res2.route.key == res1.route.key


def test_no_policy_leaves_legacy_binding_untouched(tmp_path):
    cfg = _cfg(tmp_path)
    client = LLMClient(cfg)
    client._request_local.binding = dict(vars(client))
    client._bind_request(100, 50)
    binding = client._request_local.binding
    assert binding["economy_decision"] is None
    client._validate_dispatch({})          # no raise without a policy


# ---------------------------------------------------------------------------
# WP-9621 cutover boundary under economy mode
# ---------------------------------------------------------------------------

def test_economy_cutover_scope_predicate():
    assert sc.economy_cutover_scope(True) == sc.ECONOMY_SCOPE_STAGE_LOCKED
    assert sc.economy_cutover_scope(False) \
        == sc.ECONOMY_SCOPE_UNCONSTRAINED


def test_cutover_active_economy_never_rebinds(tmp_path, monkeypatch):
    cfg = _economy_cfg(tmp_path)
    client = LLMClient(cfg)
    monkeypatch.setattr(client, "_cutover_is_active", lambda: True)
    # The authoritative cutover policy owns destination selection while a
    # chain is active; economy returns no resolution and cannot move a stage.
    assert client._enforce_model_policy() is None
    assert client.last_policy_resolution is None


# ---------------------------------------------------------------------------
# Mandatory cutover fixture (plan §7): token + spend boundaries
# ---------------------------------------------------------------------------

CUTOVER_PROFILES = {
    "main": {"base_url": HOSTED, "model": "astra-model",
             "provider": "openai", "tier": "hosted",
             "price_input_per_mtok": 1.0, "price_output_per_mtok": 0.0,
             "context_tokens": 400000,
             "api_key": "sk-test-main-000000000000"},
    "neon": {"base_url": HOSTED2, "model": "neon-model",
             "provider": "openai", "tier": "hosted",
             "price_input_per_mtok": 2.0, "price_output_per_mtok": 1.0,
             "context_tokens": 400000,
             "api_key": "sk-test-neon-000000000000"},
    "flash": {"base_url": HOSTED3, "model": "flash-model",
              "provider": "openai", "tier": "hosted",
              "price_input_per_mtok": 0.5, "price_output_per_mtok": 1.25,
              "context_tokens": 400000,
              "api_key": "sk-test-flash-000000000000"},
}


def _cutover_cfg(tmp_path, *, economy=False):
    cfg = Config()
    cfg.base_url = HOSTED
    cfg.model = "astra-model"
    cfg.provider = "openai"
    cfg.active_profile = "main"
    cfg.log_events = False
    cfg.price_input_per_mtok = 1.0
    cfg.price_output_per_mtok = 0.0
    cfg.sources["price_input_per_mtok"] = "test"
    cfg.sources["price_output_per_mtok"] = "test"
    cfg.profiles = {k: dict(v) for k, v in CUTOVER_PROFILES.items()}
    if economy:
        cfg.model_policy_mode = "economy"
        cfg.profiles["main"]["economy"] = {"min_samples": 3}
        cfg._economy_evidence = {}
    return cfg


def _ledger(tmp_path, name):
    return billing.create_task_ledger(
        f"task_{name}", max_cost_usd=0.0, strict=False,
        ledger_path=tmp_path / f"{name}.json", project_id="proj_wp9306")


def _policy_doc():
    return {"schema": sc.POLICY_SCHEMA, "revision": 0, "enabled": True,
            "initial_route": "main",
            "rules": [
                {"id": "ctx", "metric": "next_input_tokens",
                 "operator": "gte", "threshold": 270000,
                 "destination": "neon"},
                {"id": "spend", "metric": "settled_micro_usd",
                 "operator": "gte", "threshold": 10_000_000,
                 "destination": "flash"},
            ]}


def _save(ledger, cfg):
    owner = sc.owner_authority()
    prev = sc.preview_policy(cfg, _policy_doc(), owner=True)
    assert prev["ok"] is True
    sc.save_policy(ledger, cfg, _policy_doc(), expected_revision=0,
                   authority=owner)


def _quote_for_bound(cfg, target):
    q0 = billing.quote_attempt(
        cfg, payload={"model": cfg.model,
                      "messages": [{"role": "user", "content": "x"}]},
        max_tokens=10, wire_model=cfg.model)
    overhead = q0.bound_input_tokens - 1
    content = "x" * max(1, int(target) - overhead)
    q = billing.quote_attempt(
        cfg, payload={"model": cfg.model,
                      "messages": [{"role": "user", "content": content}]},
        max_tokens=10, wire_model=cfg.model)
    return q


@pytest.mark.parametrize("bound,expected_stage", [
    (269_999, 0), (270_000, 1), (270_001, 1)])
def test_token_boundary_fixture_economy_on_off(tmp_path, bound,
                                               expected_stage):
    results = {}
    for economy in (False, True):
        cfg = _cutover_cfg(tmp_path, economy=economy)
        ledger = _ledger(tmp_path, f"tok{bound}-{'eco' if economy else 'leg'}")
        _save(ledger, cfg)
        quote = _quote_for_bound(cfg, bound)
        assert quote.bound_input_tokens == bound
        prep = sc.prepare_attempt(ledger, cfg, quote)
        results[economy] = (prep["status"], prep["stage"],
                            prep.get("selected_stage"))
        # Economy on/off preserves the SAME explicit stage semantics.
    assert results[False] == results[True]
    assert results[True][0] == "ready"
    # prepare_attempt SELECTS the next stage; commit_attempt persists it.
    assert results[True][2] == expected_stage


@pytest.mark.parametrize("micro,expected_stage", [
    (9_990_000, 0), (10_000_000, 2), (10_010_000, 2)])
def test_spend_boundary_fixture_economy_on_off(tmp_path, micro,
                                               expected_stage):
    results = {}
    for economy in (False, True):
        cfg = _cutover_cfg(tmp_path, economy=economy)
        ledger = _ledger(tmp_path,
                         f"spend{micro}-{'eco' if economy else 'leg'}")
        _save(ledger, cfg)
        # Seed exact settled spend ($9.99 / $10.00 / $10.01) through the
        # authoritative reserve -> settle path (exact micro accounting).
        q_seed = billing.quote_attempt(
            cfg, payload={"model": cfg.model,
                          "messages": [{"role": "user", "content": "x"}]},
            max_tokens=1, wire_model=cfg.model)
        rid = ledger.reserve(q_seed)
        ledger.mark_dispatched(rid)
        cost = billing.compute_actual_cost(
            q_seed, {"prompt_tokens": micro, "completion_tokens": 0})
        ledger.settle(rid, cost)
        quote = _quote_for_bound(cfg, 500)
        prep = sc.prepare_attempt(ledger, cfg, quote)
        results[economy] = (prep["status"], prep["stage"],
                            prep.get("selected_stage"))
    assert results[False] == results[True]
    assert results[True][0] == "ready"
    assert results[True][2] == expected_stage


def test_late_correction_idempotent_at_cutover_counter(tmp_path):
    cfg = _cutover_cfg(tmp_path)
    ledger = _ledger(tmp_path, "late")
    _save(ledger, cfg)
    q_seed = billing.quote_attempt(
        cfg, payload={"model": cfg.model,
                      "messages": [{"role": "user", "content": "x"}]},
        max_tokens=1, wire_model=cfg.model)
    rid = ledger.reserve(q_seed)
    ledger.mark_dispatched(rid)
    cost = billing.compute_actual_cost(
        q_seed, {"prompt_tokens": 10_000_000, "completion_tokens": 0})
    first = ledger.settle(rid, cost)
    second = ledger.settle(rid, cost)     # late duplicate correction
    assert first.get("entry_id") == second.get("entry_id")
    prep = sc.prepare_attempt(ledger, cfg, _quote_for_bound(cfg, 10))
    assert prep["status"] == "ready"
    # The spend rule is rule #2: direct jump to its own stage, counted once.
    assert prep["selected_stage"] == 2


# ---------------------------------------------------------------------------
# Protected budget composition + money enforcement
# ---------------------------------------------------------------------------

def test_protected_controller_carries_routing_callbacks(tmp_path):
    from pedacito.budget_completion import BudgetCompletionController

    cfg = _cutover_cfg(tmp_path)
    ledger = _ledger(tmp_path, "protected")
    quote = billing.quote_attempt(
        cfg, payload={"model": cfg.model,
                      "messages": [{"role": "user", "content": "x"}]},
        max_tokens=10, wire_model=cfg.model)
    ctrl = BudgetCompletionController(
        ledger, total_usd=Decimal("10"), implementation_usd=Decimal("7"),
        verification_usd=Decimal("2"), recovery_usd=Decimal("1"),
        state_path=tmp_path / "completion.json")
    calls = {"check": 0, "update": 0}

    def _routing_check(state):
        calls["check"] += 1
        return None

    def _routing_update(state, reservation_id, q, decision):
        calls["update"] += 1
        return None

    rid = ctrl.reserve(quote, "implementation", "worker", None,
                       routing_check=_routing_check,
                       routing_update=_routing_update)
    assert rid
    assert calls["check"] == 1 and calls["update"] == 1
    # Exactly one reservation exists across controller + ledger.
    with ledger._locked_state(mutate=False) as state:
        assert str(rid) in (state.get("active_reservations") or {})


def test_protected_controller_refuses_unsupported_routing_callback(
        tmp_path, monkeypatch):
    from pedacito.budget_completion import BudgetCompletionController

    cfg = _cutover_cfg(tmp_path)
    ledger = _ledger(tmp_path, "legacy")
    quote = billing.quote_attempt(
        cfg, payload={"model": cfg.model,
                      "messages": [{"role": "user", "content": "x"}]},
        max_tokens=10, wire_model=cfg.model)
    ctrl = BudgetCompletionController(
        ledger, total_usd=Decimal("10"),
        implementation_usd=Decimal("7"),
        state_path=tmp_path / "completion_legacy.json")
    real_reserve = ledger.reserve

    def _legacy_reserve(q, *, now=None):
        """A ledger surface that cannot carry WP-9621 callbacks."""
        return real_reserve(q, now=now)

    monkeypatch.setattr(ledger, "reserve", _legacy_reserve)
    with pytest.raises(Exception) as ei:
        ctrl.reserve(quote, "implementation", "worker", None,
                     routing_check=lambda state: None)
    assert getattr(ei.value, "reason_code", "") \
        == "routing_callback_unsupported"
    # Refused BEFORE egress: no reservation was created.
    with ledger._locked_state(mutate=False) as state:
        assert not (state.get("active_reservations") or {})


def test_strict_ledger_concurrent_hold_refuses_second(tmp_path):
    cfg = _cutover_cfg(tmp_path)
    ledger = billing.create_task_ledger(
        "task_caps", max_cost_usd=0.00002, strict=True,
        ledger_path=tmp_path / "caps.json", project_id="proj_wp9306")
    quote = billing.quote_attempt(
        cfg, payload={"model": cfg.model,
                      "messages": [{"role": "user", "content": "x"}]},
        max_tokens=10, wire_model=cfg.model)
    rid = ledger.reserve(quote)
    assert rid
    # A second concurrent hold beyond the hard ceiling fails closed.
    with pytest.raises(billing.StrictBudgetRefusal):
        ledger.reserve(quote)