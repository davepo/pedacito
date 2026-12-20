"""WP-9306 workstream A: core integration + frozen-interface tests.

Covers the frozen execution-state/receipt interfaces workstream B wires
onto (root-scoped bounds, admission, lineage inheritance, durable
identity), the ``wp9306.decision.v1`` record robustness, economy settings
context construction and the sample fixtures B consumes. Deterministic,
offline; no network, no paid probes, no savings claims.
"""
from __future__ import annotations

import sys
import threading
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import cost_router as cr
from pedacito import model_policy as mp
from pedacito import session_ctx as scx
from pedacito.config import Config

HOSTED = "https://api.acme.test/v1"
NOW = 1_000_000.0

# ---------------------------------------------------------------------------
# SAMPLE FIXTURES FOR WORKSTREAM B (frozen shapes; round-trip verified below)
# ---------------------------------------------------------------------------
# B consumes these exact schemas when wiring tool/loop reductions and the
# benchmark comparator. They contain no credentials, prompts or private paths.

WP9306_DECISION_SAMPLE = {
    "schema": "wp9306.decision.v1",
    "selected_route_id": "rt_0000000000000000",
    "current_route_id": "rt_1111111111111111",
    "excluded": [
        {"route_id": "rt_2222222222222222",
         "reasons": ["insufficient_samples", "stale_evidence"]},
    ],
    "reasons": ["defensible_cost_advantage"],
    "uncertainty": ["insufficient_samples:rt_2222222222222222"],
    "explanation": "expected spend per verified completion over a bounded "
                   "decision tree; observed evidence only, sunk spend kept "
                   "in root reporting",
    "expected_spend_usd": "0.245",
    "expected_cost_per_completion_usd": "0.28",
    "completion_probability": "0.5",
    "cost_components": {"request": "0.10", "verification": "0.02",
                        "tools": "0.02"},
    "projected_savings_usd": "0.05",
    "sunk_spend_usd": "1.25",
    "settlement_authoritative": False,
    "sample_count": 10,
    "confidence": "moderate",
    "evidence_expiry": 1604800.0,
    "price_version": "2026-12",
    "model_version": "v1",
    "calibration_version": "cal-v1",
    "cache_state": "cold",
    "tier_recommendation": "standard",
    "eligibility": ["defensible_cost_advantage"],
    "attempt_allowance": 24,
    "remaining_deadline_s": 300.0,
    "restriction_ids": ["rate_limit_us"],
    "computed_at": 1000000.0,
}

WP9306_EXECUTION_STATE_SAMPLE = {
    "schema": "wp9306.execution-state.v1",
    "state_id": "eco_sample000000",
    "root_id": "root_sample",
    "parent_root_id": "",
    "lineage_id": "root_sample",
    "limits": {
        "max_provider_attempts": 24,
        "max_tool_calls": 200,
        "max_repeated_identical_calls": 3,
        "max_reasoning_tokens": 32000,
        "max_escalations": 2,
        "max_children": 4,
        "max_concurrent_fan_out": 2,
    },
    "counters": {
        "provider_requests": 7,
        "tool_calls": 42,
        "repeated_identical_calls": 0,
        "planner_calls": 1,
        "retries": 2,
        "reasoning_tokens_used": 1500,
        "escalations_used": 0,
        "children_spawned": 1,
        "fan_out_active": 0,
        "attempts_used": 7,
        "duplicated_read_bytes": 4096,
        "tool_output_bytes": 10240,
        "dedup_read_bytes": 4096,
        "suppressed_duplicate_tool_calls": 3,
        "compacted_output_bytes": 2048,
        "avoided_planner_calls": 1,
    },
    "created_at": 1000000.0,
}

WP9306_RECEIPT_SAMPLE = {
    "schema": "wp9306.receipt.v1",
    "root_id": "root_sample",
    "attempt_id": "att_sample01",
    "route_id": "rt_0000000000000000",
    "decision_schema": "wp9306.decision.v1",
    "outcome": "completed",
    "counters": {"provider_requests": 7, "tool_calls": 42,
                 "retries": 2, "dedup_read_bytes": 4096},
    "state_schema": "wp9306.execution-state.v1",
    "savings_claimed": False,
    "created_at": 1000000.0,
}


# ---------------------------------------------------------------------------
# Frozen execution-state interface (for B)
# ---------------------------------------------------------------------------

def test_execution_limits_defaults_and_clamping():
    limits = scx.EconomyExecutionLimits()
    assert limits.max_provider_attempts == 24
    assert limits.max_concurrent_fan_out == 2
    neg = scx.EconomyExecutionLimits(max_provider_attempts=-5,
                                     max_children=-1)
    assert neg.max_provider_attempts == 0
    assert neg.max_children == 0
    assert scx.EconomyExecutionLimits.from_dict(
        limits.to_dict()) == limits


def test_admission_bounds_enforced_before_work():
    state = scx.EconomyExecutionState(
        root_id="root1",
        limits=scx.EconomyExecutionLimits(max_provider_attempts=2,
                                          max_tool_calls=1,
                                          max_escalations=1,
                                          max_children=1,
                                          max_concurrent_fan_out=1))
    assert state.admit(scx.ECONOMY_ADMISSION_REQUEST)
    assert state.admit(scx.ECONOMY_ADMISSION_REQUEST)
    assert not state.admit(scx.ECONOMY_ADMISSION_REQUEST)
    assert state.attempts_used == 2          # refused admission consumed none
    assert state.admit(scx.ECONOMY_ADMISSION_TOOL_CALL)
    assert not state.admit(scx.ECONOMY_ADMISSION_TOOL_CALL)
    assert state.admit(scx.ECONOMY_ADMISSION_ESCALATION)
    assert not state.admit(scx.ECONOMY_ADMISSION_ESCALATION)
    assert state.admit(scx.ECONOMY_ADMISSION_CHILD)
    assert not state.admit(scx.ECONOMY_ADMISSION_CHILD)
    assert state.admit(scx.ECONOMY_ADMISSION_FAN_OUT)
    assert not state.admit(scx.ECONOMY_ADMISSION_FAN_OUT)
    state.release_fan_out()
    assert state.admit(scx.ECONOMY_ADMISSION_FAN_OUT)
    assert not state.admit("unknown_kind")


def test_children_inherit_root_allowance_never_fresh():
    root = scx.EconomyExecutionState(
        root_id="root1",
        limits=scx.EconomyExecutionLimits(max_provider_attempts=2))
    assert root.admit(scx.ECONOMY_ADMISSION_REQUEST)
    child = root.derive_child()
    assert child is root                     # same root-scoped state
    assert child.root_id == "root1"
    assert child.admit(scx.ECONOMY_ADMISSION_REQUEST)
    assert root.attempts_used == 2           # child consumed root budget
    grandchild = child.derive_child()
    assert grandchild is root
    assert not root.admit(scx.ECONOMY_ADMISSION_REQUEST)
    assert not grandchild.admit(scx.ECONOMY_ADMISSION_REQUEST)


def test_concurrent_admission_is_synchronized():
    state = scx.EconomyExecutionState(
        root_id="root1",
        limits=scx.EconomyExecutionLimits(max_provider_attempts=10))
    granted = []
    lock = threading.Lock()

    def worker():
        ok = state.admit(scx.ECONOMY_ADMISSION_REQUEST)
        with lock:
            granted.append(ok)

    threads = [threading.Thread(target=worker) for _ in range(40)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sum(1 for g in granted if g) == 10
    assert state.attempts_used == 10


def test_durable_identity_survives_restart():
    state = scx.EconomyExecutionState(root_id="root-restart",
                                      parent_root_id="root-parent",
                                      lineage_id="lin-1")
    state.record_provider_request()
    state.record_retry()
    state.record_dedup_read(2048)
    state.record_tool_output(512)
    assert state.use_reasoning(100)
    snapshot = state.to_dict()
    restored = scx.EconomyExecutionState.from_dict(snapshot)
    assert restored.root_id == "root-restart"
    assert restored.parent_root_id == "root-parent"
    assert restored.lineage_id == "lin-1"
    assert restored.provider_requests == 1
    assert restored.retries == 1
    assert restored.dedup_read_bytes == 2048
    assert restored.duplicated_read_bytes == 2048
    assert restored.tool_output_bytes == 512
    assert restored.reasoning_tokens_used == 100
    # Reasoning bound still enforced after restore.
    tight = scx.EconomyExecutionState.from_dict(
        {**snapshot, "limits": {**snapshot["limits"],
                                "max_reasoning_tokens": 100}})
    assert not tight.use_reasoning(1)


def test_objective_counters_exposed_for_b():
    state = scx.EconomyExecutionState(root_id="root1")
    state.record_provider_request()
    state.record_provider_request()
    state.record_retry()
    state.record_tool_output(100)
    state.record_dedup_read(50)
    state.record_suppressed_tool_call()
    state.record_compacted_output(20)
    counters = state.snapshot_counters()
    # Objective observations B wires -- never translated into savings claims.
    assert counters["provider_requests"] == 2
    assert counters["retries"] == 1
    assert counters["tool_output_bytes"] == 100
    assert counters["duplicated_read_bytes"] == 50
    assert counters["dedup_read_bytes"] == 50
    assert counters["suppressed_duplicate_tool_calls"] == 1
    assert counters["compacted_output_bytes"] == 20
    assert state.record_repeated_identical_call() is True


def test_economy_state_for_cfg_and_lineage():
    state = scx.EconomyExecutionState(root_id="root-cfg")
    cfg = Config()
    cfg._economy_execution_state = state
    assert scx.economy_state_for_cfg(cfg) is state
    # Mapping form (durable lineage carry) reconstructs with root identity.
    cfg2 = Config()
    cfg2._economy_execution_state = state.to_dict()
    inherited = scx.economy_state_for_cfg(cfg2)
    assert inherited is not None
    assert inherited.root_id == "root-cfg"
    assert scx.economy_state_for_cfg(None) is None
    cfg3 = Config()
    assert scx.economy_state_for_cfg(cfg3) is None


def test_session_context_carries_economy_state():
    ctx = scx.SessionContext()
    assert ctx.economy_state is None
    state = scx.EconomyExecutionState(root_id="root-ctx")
    ctx.economy_state = state
    assert ctx.economy_state.root_id == "root-ctx"


# ---------------------------------------------------------------------------
# Frozen receipt interface (for B)
# ---------------------------------------------------------------------------

def test_receipt_roundtrip_and_redaction():
    receipt = scx.EconomyReceipt(
        root_id="root1", attempt_id="att1",
        route_id=cr.redact_route_id(f"{HOSTED}|model"),
        decision_schema=cr.WP9306_DECISION_SCHEMA,
        outcome="completed",
        counters={"provider_requests": 3, "dedup_read_bytes": 10})
    blob = receipt.to_dict()
    assert blob["schema"] == "wp9306.receipt.v1"
    assert blob["savings_claimed"] is False
    assert HOSTED not in str(blob)
    assert "api_key" not in str(blob)
    back = scx.EconomyReceipt.from_dict(blob)
    assert back.root_id == receipt.root_id
    assert back.counters == receipt.counters
    assert back.decision_schema == cr.WP9306_DECISION_SCHEMA


def test_sample_fixtures_roundtrip_for_b():
    decision = cr.WP9306Decision.from_dict(WP9306_DECISION_SAMPLE)
    assert decision.schema == "wp9306.decision.v1"
    assert decision.expected_spend_usd == Decimal("0.245")
    assert decision.expected_cost_per_completion_usd == Decimal("0.28")
    assert decision.completion_probability == Decimal("0.5")
    assert decision.sunk_spend_usd == Decimal("1.25")
    assert decision.settlement_authoritative is False
    assert decision.to_dict() == WP9306_DECISION_SAMPLE

    state = scx.EconomyExecutionState.from_dict(WP9306_EXECUTION_STATE_SAMPLE)
    assert state.root_id == "root_sample"
    assert state.provider_requests == 7
    assert state.limits.max_provider_attempts == 24
    assert state.to_dict() == WP9306_EXECUTION_STATE_SAMPLE

    receipt = scx.EconomyReceipt.from_dict(WP9306_RECEIPT_SAMPLE)
    assert receipt.root_id == "root_sample"
    assert receipt.savings_claimed is False
    assert receipt.to_dict() == WP9306_RECEIPT_SAMPLE


def test_decision_from_dict_tolerates_partial_records():
    partial = cr.WP9306Decision.from_dict({"selected_route_id": "rt_x"})
    assert partial.selected_route_id == "rt_x"
    assert partial.expected_spend_usd is None
    assert partial.cost_components == {}
    assert partial.reasons == ()
    empty = cr.WP9306Decision.from_dict({})
    assert empty.schema == "wp9306.decision.v1"


# ---------------------------------------------------------------------------
# Evidence/policy primitives
# ---------------------------------------------------------------------------

def test_evidence_decimal_coercion_and_probability():
    ev = cr.RouteCompletionEvidence(
        sample_count=10, verified_completions=7, verified_failures=3,
        request_cost_usd=0.25)            # float coerced through str
    assert ev.request_cost_usd == Decimal("0.25")
    assert ev.completion_probability() == Decimal("0.7")
    unobserved = cr.RouteCompletionEvidence()
    assert unobserved.completion_probability() is None
    assert unobserved.observed_attempts == 0
    neg = cr.RouteCompletionEvidence(sample_count=-3,
                                     verified_failures=-1)
    assert neg.sample_count == 0 and neg.verified_failures == 0


def test_economy_policy_clamps_and_defaults():
    policy = cr.EconomyPolicy(max_attempts=0, max_escalations=-2,
                              min_samples=0)
    assert policy.max_attempts >= 1
    assert policy.max_escalations >= 0
    assert policy.min_samples >= 1
    default = cr.EconomyPolicy()
    assert default.max_evidence_age_s == 604800.0
    assert default.min_switch_advantage == 0.02


# ---------------------------------------------------------------------------
# Economy context construction (activation)
# ---------------------------------------------------------------------------

def _cfg(tmp_path, **kw):
    cfg = Config()
    cfg.base_url = HOSTED
    cfg.model = "m"
    cfg.provider = "acme"
    cfg.log_events = False
    cfg.profiles = {"main": {"base_url": HOSTED, "model": "m",
                             "provider": "acme", "tier": "hosted"}}
    for key, value in kw.items():
        setattr(cfg, key, value)
    return cfg


def test_economy_context_requires_explicit_settings(tmp_path):
    cfg = _cfg(tmp_path)
    route = mp.Route(provider="acme", endpoint=HOSTED, model="m",
                     price_input_per_mtok=1.0, price_output_per_mtok=1.0)
    assert mp.economy_context_from_cfg(cfg, routes=[route]) is None
    cfg.model_policy_mode = "economy"
    assert mp.economy_context_from_cfg(cfg, routes=[route]) is None
    cfg.cost_optimization = "off"
    cfg.economy_settings = {"min_samples": 2}
    # Explicit disable wins even with settings present.
    assert mp.economy_context_from_cfg(cfg, routes=[route]) is None


def test_economy_context_carries_policy_and_evidence(tmp_path):
    cfg = _cfg(tmp_path, model_policy_mode="economy")
    cfg.economy_settings = {
        "min_samples": 4, "max_attempts": 2, "max_escalations": 0,
        "min_switch_advantage": 0.05, "restriction_ids": ["cap_usd"],
        "min_completion_rate": 0.5, "max_liability_usd": 3.0,
    }
    route = mp.Route(provider="acme", endpoint=HOSTED, model="m",
                     price_input_per_mtok=1.0, price_output_per_mtok=1.0)
    cfg._economy_evidence = {
        route.key: {"sample_count": 8, "verified_completions": 6,
                    "verified_failures": 2, "last_observed_at": NOW,
                    "dated_rates": True, "request_cost_usd": "0.10"},
        "bad-entry": object(),            # invalid evidence is dropped
    }
    ctx = mp.economy_context_from_cfg(
        cfg, routes=[route], current_route=route, spent_usd=1.5,
        deadline_s=60.0, now=NOW)
    assert ctx is not None
    assert ctx.policy.min_samples == 4
    assert ctx.policy.max_attempts == 2
    assert ctx.policy.max_escalations == 0
    assert ctx.policy.min_switch_advantage == 0.05
    assert ctx.policy.min_completion_rate == Decimal("0.5")
    assert ctx.policy.max_liability_usd == Decimal("3.0")
    assert ctx.restriction_ids == ("cap_usd",)
    assert ctx.spent_usd == Decimal("1.5")
    assert ctx.remaining_deadline_s == 60.0
    assert route.key in ctx.evidence
    assert "bad-entry" not in ctx.evidence


def test_flat_rate_provider_plan_marks_hosted_routes(tmp_path):
    cfg = _cfg(tmp_path, model_policy_mode="economy",
               provider_plan="flat-rate")
    cfg.economy_settings = {"min_samples": 2}
    route = mp.Route(provider="acme", endpoint=HOSTED, model="m",
                     price_input_per_mtok=1.0, price_output_per_mtok=1.0)
    local = mp.Route(provider="local", endpoint="http://127.0.0.1:1/v1",
                     model="l", local=True)
    ctx = mp.economy_context_from_cfg(cfg, routes=[route, local], now=NOW)
    assert ctx is not None
    assert route.key in ctx.flat_rate_keys
    assert local.key not in ctx.flat_rate_keys


def test_economy_settings_from_active_profile_table(tmp_path):
    cfg = _cfg(tmp_path)
    cfg.active_profile = "main"
    cfg.profiles["main"]["economy"] = {"max_attempts": 5}
    settings = mp.economy_settings_from_cfg(cfg)
    assert settings is not None
    assert settings.max_attempts == 5
    # Programmatic attribute wins over the profile table.
    cfg.economy_settings = {"max_attempts": 7}
    assert mp.economy_settings_from_cfg(cfg).max_attempts == 7