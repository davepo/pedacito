"""WP-9619 P0 Repair 1 — backend regression tests (backend/shared/transports).

Regression coverage for the independent INITIAL gate findings fixed by this
repair (WP9619-F01..F13 backend scope):

- F01: impossible overlaps / conflicting aliases / malformed optional
  components can never settle as complete/exact; strict settlement poisons
  and refuses; cached tokens above the prompt are never charged.
- F02: scoped summary/rule counters from the queried scope/day/as_of inside
  one locked snapshot; poisoned/unknown exposure marks spend evidence
  unknown.
- F03: corrupt ledger files never mask as fresh/exact $0 and are never
  overwritten; visible uncertainty everywhere.
- F04: protected verification/recovery funds never advertised as generally
  spendable; uncapped ledgers stay uncapped even with a controller; exact
  Decimal/micro-USD; project_id-scoped cap constraints.
- F05: transport normalizers preserve presence (absent stays absent,
  explicit zero preserved, malformed propagates raw) across buffered and
  SSE paths.
- F06: correction no-ops are true byte/revision no-ops; negative/nonfinite
  amounts raise BillingError; usage_status/money evidence stay consistent;
  monotonicity scoped per (source_id, target_entry_id).
- F07: settle persists provider_total_tokens and effective post-requote
  tier/rates; detail rows preserve None for missing components.
- F08: _safe_id rejects traversal; symlinked billing dirs refused; CSV
  scrubbed + injection-guarded; aggregate redacts vector keys and totals
  across all ledgers.
- F09: transitive durable-lineage tree scope with retry preservation.
- F11: statement amount fallback only without explicit IDs.
- F13: UsageStreamTracker wired into real streaming transports.

No external network: loopback fixtures only.
"""
from __future__ import annotations

import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import billing  # noqa: E402
from pedacito import instance_paths  # noqa: E402
from pedacito import usage_reporting as ur  # noqa: E402
from pedacito.config import Config  # noqa: E402


def _cfg(**kw) -> Config:
    cfg = Config()
    cfg.base_url = "http://127.0.0.1:9999/v1"
    cfg.provider = "openai"
    cfg.model = "gpt-mock"
    cfg.tier = "hosted"
    cfg.active_tier = "hosted"
    cfg.active_profile = "mock"
    cfg.api_key = "sk-mock-wp9619-000000000000"
    cfg.log_sessions = False
    cfg.log_events = False
    cfg.circuit_breaker = False
    cfg.price_input_per_mtok = 2.0
    cfg.price_output_per_mtok = 8.0
    cfg.price_cached_per_mtok = 0.5
    cfg.price_cache_write_per_mtok = 8.0
    cfg.sources["price_input_per_mtok"] = "profile 'mock' (explicit)"
    cfg.sources["price_output_per_mtok"] = "profile 'mock' (explicit)"
    cfg.sources["price_cached_per_mtok"] = "profile 'mock' (explicit)"
    cfg.sources["price_cache_write_per_mtok"] = "profile 'mock' (explicit)"
    for k, v in kw.items():
        setattr(cfg, k, v)
    return cfg


def _quote(cfg: Config, **kw):
    kw.setdefault("max_tokens", 200)
    return billing.quote_attempt(
        cfg,
        payload={"model": cfg.model,
                 "messages": [{"role": "user", "content": "hi"}]},
        wire_model=cfg.model, **kw)


R7_USAGE = {
    "prompt_tokens": 1000,          # includes 400 cached
    "completion_tokens": 200,       # includes 80 reasoning
    "cached_tokens": 400,
    "cache_write_tokens": 0,
    "completion_tokens_details": {"reasoning_tokens": 80},
    "total_tokens": 1200,
}


def _settle(ledger, cfg, usage, *, now=None, **quote_kw):
    quote = _quote(cfg, **quote_kw)
    rid = ledger.reserve(quote, now=now)
    ledger.mark_dispatched(rid, now=now)
    cost = billing.compute_actual_cost(quote, usage)
    entry = ledger.settle(rid, cost, seconds=0.1, now=now)
    return rid, quote, cost, entry


@pytest.fixture()
def ledger(tmp_path):
    return billing.create_task_ledger(
        "task_repair1", max_cost_usd=0.0, strict=False,
        ledger_path=tmp_path / "ledger.json", project_id="proj_a")


# ============================================================ WP9619-F01


def test_f01_cached_above_prompt_never_complete_never_charged():
    cfg = _cfg()
    quote = _quote(cfg)
    usage = {
        "prompt_tokens": 1000, "completion_tokens": 200,
        "cached_tokens": 1500,  # impossible: cached > prompt
    }
    cost = billing.compute_actual_cost(quote, usage)
    assert cost.usage_reported is False
    assert cost.usage_status != "complete"
    assert cost.actual_usd is None
    # Cached tokens above the prompt are never charged; the full prompt
    # bills as fresh input (defensible upper bound).
    assert cost.cached_tokens == 0
    assert cost.cache_write_tokens == 0
    assert cost.fresh_input_tokens == 1000
    assert cost.usage_evidence["checks"]["impossible_overlap"] is True
    # Upper-bound liability retained: estimate covers the full prompt.
    assert cost.estimated_micro_usd == 1000 * 2 + 200 * 8


def test_f01_strict_settle_poisons_and_refuses_impossible_usage(tmp_path):
    led = billing.BillingLedger(
        tmp_path / "strict.json", root_task_id="t_f01",
        max_cost_usd=10.0, strict=True)
    cfg = _cfg()
    quote = _quote(cfg)
    rid = led.reserve(quote)
    led.mark_dispatched(rid)
    cost = billing.compute_actual_cost(
        quote, {"prompt_tokens": 1000, "completion_tokens": 200,
                "cached_tokens": 1500})
    with pytest.raises(billing.StrictBudgetRefusal):
        led.settle(rid, cost)
    state = json.loads((tmp_path / "strict.json").read_text(encoding="utf-8"))
    assert state["poisoned"] is True
    ent = state["entries"][-1]
    assert ent["status"] == "ambiguous_retained"
    assert ent["actual_usd"] is None
    # Upper-bound liability retained, never settled exact.
    assert ent["retained_liability_micro_usd"] > 0


@pytest.mark.parametrize("usage", [
    # reasoning above completion (impossible subset)
    {"prompt_tokens": 1000, "completion_tokens": 200, "reasoning_tokens": 300},
    # conflicting prompt aliases
    {"prompt_tokens": 1000, "input_tokens": 500, "completion_tokens": 200},
    # negative cached
    {"prompt_tokens": 1000, "completion_tokens": 200, "cached_tokens": -50},
    # string cached
    {"prompt_tokens": 1000, "completion_tokens": 200, "cached_tokens": "bad"},
    # NaN cached
    {"prompt_tokens": 1000, "completion_tokens": 200,
     "cached_tokens": float("nan")},
    # inconsistent provider total
    {"prompt_tokens": 1000, "completion_tokens": 200, "total_tokens": 9999},
])
def test_f01_invalid_optional_components_block_complete(usage):
    cfg = _cfg()
    quote = _quote(cfg)
    cost = billing.compute_actual_cost(quote, dict(usage))
    assert cost.usage_reported is False
    assert cost.usage_status != "complete"
    assert cost.actual_usd is None
    assert cost.is_estimated is True


def test_f01_valid_complete_usage_still_exact():
    # Guard against over-correction: R7 fixture and explicit zeros stay
    # complete/exact.
    cfg = _cfg()
    cost = billing.compute_actual_cost(_quote(cfg), dict(R7_USAGE))
    assert cost.usage_status == "complete"
    assert cost.actual_micro_usd == 3000
    cost0 = billing.compute_actual_cost(
        _quote(cfg),
        {"prompt_tokens": 0, "completion_tokens": 0,
         "cached_tokens": 0, "cache_write_tokens": 0,
         "completion_tokens_details": {"reasoning_tokens": 0}})
    assert cost0.usage_status == "complete"
    assert cost0.actual_usd == 0.0


# ============================================================ WP9619-F02


def test_f02_scoped_summary_and_rule_counters(tmp_path):
    led = billing.BillingLedger(
        tmp_path / "scoped.json", root_task_id="t_f02", max_cost_usd=0.0)
    cfg = _cfg()
    t1 = 1704067200.0 + 3600          # 2024-01-01T01:00:00Z
    t2 = 1704067200.0 + 86400 + 3600  # 2024-01-02T01:00:00Z
    # sess1 Day 1: 1000*$2/M + 200*$8/M = $0.0036 (3600 micro-USD)
    _settle(led, cfg,
            {"prompt_tokens": 1000, "completion_tokens": 200},
            now=t1, session_id="sess1")
    # sess2 Day 2: 2.5M*$2/M = $5.00 (5,000,000 micro-USD)
    _settle(led, cfg,
            {"prompt_tokens": 2_500_000, "completion_tokens": 0},
            now=t2, session_id="sess2")

    rep_sess = ur.project_usage(
        led, ur.UsageQuery(scope="session", session_id="sess1"))
    assert rep_sess["detail"]["attempts"].__len__() == 1
    assert rep_sess["summary"]["known_cost"]["amount_micro_usd"] == 3600
    assert rep_sess["rule_counters"]["counters"][
        "cumulative_settled_spend"]["value_micro_usd"] == 3600
    assert rep_sess["rule_counters"]["counters"][
        "cumulative_session_tokens"]["value"] == 1200
    assert rep_sess["coverage"]["dispatched_attempts"] == 1

    rep_day = ur.project_usage(
        led, ur.UsageQuery(scope="day", day="2024-01-02"))
    assert len(rep_day["detail"]["attempts"]) == 1
    assert rep_day["summary"]["known_cost"]["amount_micro_usd"] == 5_000_000
    assert rep_day["rule_counters"]["counters"][
        "cumulative_settled_spend"]["value_micro_usd"] == 5_000_000

    rep_all = ur.project_usage(led, ur.UsageQuery())
    assert rep_all["summary"]["known_cost"]["amount_micro_usd"] == 5_003_600
    # One locked snapshot: the publication revision matches the ledger.
    assert rep_all["identity"]["ledger_revision"] == led.ledger_revision()
    assert rep_all["headroom"]["status"] in ("uncapped", "unbounded")


def test_f02_poisoned_ledger_spend_evidence_unknown(tmp_path):
    led = billing.BillingLedger(
        tmp_path / "poison.json", root_task_id="t_f02p",
        max_cost_usd=10.0, strict=True)
    cfg = _cfg()
    quote = _quote(cfg)
    rid = led.reserve(quote)
    led.mark_dispatched(rid)
    cost = billing.compute_actual_cost(quote, None, prompt_est=100)
    with pytest.raises(billing.StrictBudgetRefusal):
        led.settle(rid, cost)
    rep = ur.project_usage(led, ur.UsageQuery())
    spend = rep["rule_counters"]["counters"]["cumulative_settled_spend"]
    assert spend["evidence"] == "unknown"
    assert "ledger_poisoned" in spend["blocking_reasons"]


def test_f02_as_of_scope_filters_summary(tmp_path):
    led = billing.BillingLedger(
        tmp_path / "asof.json", root_task_id="t_f02a", max_cost_usd=0.0)
    cfg = _cfg()
    t1 = 1704067200.0
    t2 = 1704067200.0 + 7200
    _settle(led, cfg, {"prompt_tokens": 1000, "completion_tokens": 200},
            now=t1, session_id="s1")
    _settle(led, cfg, {"prompt_tokens": 1000, "completion_tokens": 200},
            now=t2, session_id="s2")
    rep = ur.project_usage(
        led, ur.UsageQuery(scope="session", session_id="s1", as_of=t1 + 1))
    assert len(rep["detail"]["attempts"]) == 1
    assert rep["summary"]["known_cost"]["amount_micro_usd"] == 3600


# ============================================================ WP9619-F03


def test_f03_corrupt_readonly_ledger_visible_uncertainty(tmp_path):
    path = tmp_path / "corrupt.json"
    led = billing.BillingLedger(
        path, root_task_id="t_f03", max_cost_usd=5.0)
    _settle(led, _cfg(), dict(R7_USAGE))
    path.write_text("{not valid json!!!", encoding="utf-8")

    ro = billing.BillingLedger.open_read_only(path)
    assert ro.read_only is True
    assert ro.state_integrity == "corrupt"
    rep = ur.project_usage(ro, ur.UsageQuery())
    assert rep["identity"]["freshness"] == "corrupt"
    assert rep["warnings"]
    assert rep["summary"]["known_cost"]["amount_micro_usd"] is None
    assert rep["headroom"]["status"] == "unavailable"
    assert rep["headroom"]["amount_micro_usd"] is None
    spend = ur.rule_counters(rep)["counters"]["cumulative_settled_spend"]
    assert spend["evidence"] == "unknown"
    assert "corrupt_ledger" in spend["blocking_reasons"]
    # Corrupt durable state is never overwritten.
    assert path.read_text(encoding="utf-8") == "{not valid json!!!"
    # Mutating operations on a read-only handle stay refused.
    with pytest.raises(billing.BillingError):
        ro.reserve(_quote(_cfg()))


def test_f03_corrupt_file_never_overwritten_by_projection(tmp_path):
    # Writer-shaped handles projecting a corrupt file must also never
    # rewrite it (defense in depth for consumer bare views).
    path = tmp_path / "corrupt2.json"
    led = billing.BillingLedger(
        path, root_task_id="t_f03w", max_cost_usd=5.0)
    _settle(led, _cfg(), dict(R7_USAGE))
    path.write_text("{corrupt", encoding="utf-8")
    bytes0 = path.read_bytes()
    rev0 = led.ledger_revision()
    rep = ur.project_usage(led, ur.UsageQuery())
    assert rep["identity"]["freshness"] == "corrupt"
    assert path.read_bytes() == bytes0
    assert led.ledger_revision() == rev0


# ============================================================ WP9619-F04


class _FakeController:
    """Minimal controller stub for the protected-allocation interface."""

    def __init__(self, remaining: dict[str, int]):
        self._remaining = dict(remaining)

    def remaining_micro_usd(self, category: str = "implementation") -> int:
        return int(self._remaining.get(str(category), 0))

    def remaining_usd(self, category: str = "implementation"):
        from decimal import Decimal
        return Decimal(self.remaining_micro_usd(category)) / Decimal(10**6)


def test_f04_protected_funds_never_advertised_spendable(tmp_path):
    led = billing.BillingLedger(
        tmp_path / "prot.json", root_task_id="t_f04",
        max_cost_usd=10.0, strict=True)
    cfg = _cfg()
    # Spend $5.0108 -> $4.9892 ledger remaining.
    _settle(led, cfg,
            {"prompt_tokens": 2_505_400, "completion_tokens": 0})
    ctrl = _FakeController({
        "implementation": 5_000_000,
        "verification": 3_000_000,
        "recovery": 2_000_000,
    })
    hr = ur.compute_headroom(led, controller=ctrl)
    assert hr["status"] == "bounded"
    # Protected $5.00 exceeds the $4.9892 ledger remainder: nothing
    # generally spendable is advertised.
    assert hr["amount_micro_usd"] == 0
    assert hr["amount_usd"] == 0.0
    cats = hr["protected_allocations"]["categories"]
    assert cats["verification"]["protected"] is True
    assert cats["recovery"]["protected"] is True
    assert cats["implementation"]["protected"] is False


def test_f04_protected_subtracted_from_bounded_headroom(tmp_path):
    led = billing.BillingLedger(
        tmp_path / "prot2.json", root_task_id="t_f04b",
        max_cost_usd=10.0, strict=True)
    cfg = _cfg()
    _settle(led, cfg, {"prompt_tokens": 1_000_000, "completion_tokens": 0})
    # $2.00 spent -> $8.00 remaining; $1.00 protected -> $7.00 spendable.
    ctrl = _FakeController({
        "implementation": 8_000_000,
        "verification": 1_000_000,
        "recovery": 0,
    })
    hr = ur.compute_headroom(led, controller=ctrl)
    assert hr["status"] == "bounded"
    assert hr["amount_micro_usd"] == 7_000_000
    assert abs(hr["amount_usd"] - 7.0) < 1e-9


def test_f04_uncapped_with_controller_stays_uncapped(tmp_path):
    led = billing.BillingLedger(
        tmp_path / "uncapped.json", root_task_id="t_f04c",
        max_cost_usd=0.0)
    ctrl = _FakeController({"implementation": 5_000_000,
                            "verification": 0, "recovery": 0})
    hr = ur.compute_headroom(led, controller=ctrl)
    assert hr["status"] == "uncapped"
    assert hr["amount_usd"] is None
    assert hr["amount_micro_usd"] is None
    # Protected allocations stay reported separately.
    assert hr["protected_allocations"]["categories"]


def test_f04_strict_uncapped_with_controller_unbounded(tmp_path):
    led = billing.BillingLedger(
        tmp_path / "uncapped_strict.json", root_task_id="t_f04d",
        max_cost_usd=0.0, strict=True)
    ctrl = _FakeController({"implementation": 5_000_000,
                            "verification": 0, "recovery": 0})
    hr = ur.compute_headroom(led, controller=ctrl)
    assert hr["status"] == "unbounded"
    assert hr["amount_usd"] is None


def test_f04_headroom_exact_micro_and_project_scoped(tmp_path):
    led = billing.BillingLedger(
        tmp_path / "pl.json", root_task_id="t_f04e",
        max_cost_usd=0.0, project_limits_usd={"proj_a": 10.0,
                                              "proj_b": 2.0})
    cfg = _cfg()
    _settle(led, cfg, {"prompt_tokens": 1800, "completion_tokens": 0},
            project_id="proj_a")
    # Exact Decimal/micro-USD: $10 - $0.0036 = $9.9964 -> 9,996,400 micro.
    hr_a = ur.compute_headroom(led, project_id="proj_a")
    assert hr_a["status"] == "bounded"
    assert hr_a["amount_micro_usd"] == 9_996_400
    names_a = [c["name"] for c in hr_a["constraints"]]
    assert "project_cap:proj_a" in names_a
    assert "project_cap:proj_b" not in names_a
    # Without a project filter, every configured limit applies.
    hr_all = ur.compute_headroom(led)
    names_all = [c["name"] for c in hr_all["constraints"]]
    assert "project_cap:proj_a" in names_all
    assert "project_cap:proj_b" in names_all


# ============================================================ WP9619-F05


def test_f05_openai_normalizer_presence_preserved():
    from pedacito import transport_openai as to
    out = to._normalise_usage({"input_tokens": 1000, "output_tokens": 200})
    assert out == {"prompt_tokens": 1000, "completion_tokens": 200}
    assert "cached_tokens" not in out
    # Explicit zeros preserved.
    out0 = to._normalise_usage({
        "input_tokens": 10, "output_tokens": 5, "cached_tokens": 0,
        "total_tokens": 0,
        "output_tokens_details": {"reasoning_tokens": 0}})
    assert out0["cached_tokens"] == 0
    assert out0["total_tokens"] == 0
    assert out0["reasoning_tokens"] == 0
    assert out0["completion_tokens_details"] == {"reasoning_tokens": 0}
    # Malformed optional field propagates raw for downstream rejection.
    bad = to._normalise_usage({
        "input_tokens": 1000, "output_tokens": 200, "cached_tokens": -5})
    assert bad["cached_tokens"] == -5
    ev = billing.normalize_usage_evidence(bad)
    assert ev["components"]["cached_input"]["valid"] is False


def test_f05_anthropic_buffered_presence_preserved():
    from pedacito import transport_anthropic as ta
    got = ta.parse_json_response({
        "content": [{"type": "text", "text": "x"}],
        "usage": {"input_tokens": 100, "output_tokens": 20},
    })
    assert got["usage"]["prompt_tokens"] == 100
    assert got["usage"]["completion_tokens"] == 20
    assert "cached_tokens" not in got["usage"]
    assert "cache_write_tokens" not in got["usage"]
    # Explicit zero cache fields preserved.
    got0 = ta.parse_json_response({
        "content": [{"type": "text", "text": "x"}],
        "usage": {"input_tokens": 100, "output_tokens": 20,
                  "cache_read_input_tokens": 0,
                  "cache_creation_input_tokens": 0},
    })
    assert got0["usage"]["cached_tokens"] == 0
    assert got0["usage"]["cache_write_tokens"] == 0
    assert got0["usage"]["prompt_tokens"] == 100
    # Malformed cache field propagates raw; additive prompt stays unknown.
    bad = ta.parse_json_response({
        "content": [{"type": "text", "text": "x"}],
        "usage": {"input_tokens": 100, "output_tokens": 20,
                  "cache_read_input_tokens": -5},
    })
    assert bad["usage"]["cached_tokens"] == -5
    assert "prompt_tokens" not in bad["usage"]


def test_f05_anthropic_sse_absent_cache_fields_stay_absent():
    from pedacito import transport_anthropic as ta
    lines = [
        'data: {"type":"message_start","message":{"usage":'
        '{"input_tokens":100}}}',
        'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},'
        '"usage":{"output_tokens":20}}',
        'data: {"type":"message_stop"}',
    ]

    class Resp:
        def iter_lines(self, decode_unicode=False):
            yield from lines

    got = ta.parse_sse_stream(Resp())
    assert got["usage"] == {"prompt_tokens": 100, "completion_tokens": 20}
    assert "cached_tokens" not in got["usage"]
    assert "cache_write_tokens" not in got["usage"]


def test_f05_gemini_presence_and_explicit_zeros():
    from pedacito import transport_gemini as tg
    out = tg._normalise_usage({
        "promptTokenCount": 10, "candidatesTokenCount": 5,
        "thoughtsTokenCount": 0})
    assert "cached_tokens" not in out
    assert out["completion_tokens"] == 5
    assert out["completion_tokens_details"] == {"reasoning_tokens": 0}
    # Explicit zero total preserved; malformed cached propagates raw.
    bad = tg._normalise_usage({
        "promptTokenCount": 10, "candidatesTokenCount": 5,
        "cachedContentTokenCount": -5, "totalTokenCount": 0})
    assert bad["cached_tokens"] == -5
    assert bad["total_tokens"] == 0


def test_f05_responses_sse_malformed_cached_propagates():
    from pedacito import transport_openai as to
    lines = [
        'data: {"type":"response.completed","response":{"id":"resp_1",'
        '"status":"completed","usage":{"input_tokens":100,'
        '"output_tokens":50,"input_tokens_details":{"cached_tokens":-5}}}}',
        "data: [DONE]",
    ]

    class Resp:
        def iter_lines(self, decode_unicode=False):
            yield from lines

    got = to.parse_sse_stream(Resp())
    assert got["usage"]["cached_tokens"] == -5
    ev = billing.normalize_usage_evidence(got["usage"])
    assert ev["components"]["cached_input"]["valid"] is False


# ============================================================ WP9619-F06


def _two_settled(tmp_path, *, name="f06"):
    path = tmp_path / f"{name}.json"
    led = billing.BillingLedger(
        path, root_task_id="t_f06", max_cost_usd=0.0)
    cfg = _cfg()
    rid_a, _, _, _ = _settle(
        led, cfg, {"prompt_tokens": 1000, "completion_tokens": 200},
        attempt_id="att_a")
    rid_b, _, _, _ = _settle(
        led, cfg, {"prompt_tokens": 1000, "completion_tokens": 200},
        attempt_id="att_b")
    return led, path, cfg, rid_a, rid_b


def test_f06_noop_corrections_leave_bytes_and_revision(tmp_path):
    led, path, cfg, rid_a, _ = _two_settled(tmp_path)
    corr = {"source_id": "s1", "sequence": 1, "version": 1,
            "reservation_id": rid_a, "actual_micro_usd": 3000}
    res = led.apply_receipt_correction(corr)
    assert res["status"] == "applied"
    bytes1 = path.read_bytes()
    rev1 = led.ledger_revision()

    # Duplicate: true no-op.
    dup = led.apply_receipt_correction(corr)
    assert dup["status"] == "duplicate"
    assert path.read_bytes() == bytes1
    assert led.ledger_revision() == rev1
    # Same source+sequence, different content: conflict, true no-op.
    con = led.apply_receipt_correction(dict(corr, actual_micro_usd=3100))
    assert con["status"] == "conflict"
    assert path.read_bytes() == bytes1
    assert led.ledger_revision() == rev1
    # Stale version from same source: true no-op.
    stale = {"source_id": "s1", "sequence": 2, "version": 0,
             "reservation_id": rid_a, "actual_micro_usd": 2900}
    st = led.apply_receipt_correction(stale)
    assert st["status"] == "stale"
    assert path.read_bytes() == bytes1
    assert led.ledger_revision() == rev1
    # Unknown target: true no-op (never creates/rewrites the file).
    unk = led.apply_receipt_correction({
        "source_id": "s9", "sequence": 1, "version": 1,
        "reservation_id": "res_nope", "actual_micro_usd": 100})
    assert unk["status"] == "unknown_target"
    assert path.read_bytes() == bytes1
    assert led.ledger_revision() == rev1


def test_f06_negative_and_nonfinite_actual_usd_rejected(tmp_path):
    led, path, cfg, rid_a, _ = _two_settled(tmp_path)
    bytes0 = path.read_bytes()
    with pytest.raises(billing.BillingError):
        led.apply_receipt_correction({
            "source_id": "s1", "sequence": 1, "version": 1,
            "reservation_id": rid_a, "actual_usd": -5.0})
    with pytest.raises(billing.BillingError):
        led.apply_receipt_correction({
            "source_id": "s2", "sequence": 1, "version": 1,
            "reservation_id": rid_a, "actual_usd": float("nan")})
    with pytest.raises(billing.BillingError):
        led.apply_receipt_correction({
            "source_id": "s3", "sequence": 1, "version": 1,
            "reservation_id": rid_a, "actual_usd": float("inf")})
    # Rejections never touch the durable state.
    assert path.read_bytes() == bytes0


def test_f06_correction_updates_usage_status_and_money_evidence(tmp_path):
    path = tmp_path / "f06c.json"
    led = billing.BillingLedger(
        path, root_task_id="t_f06c", max_cost_usd=0.0)
    cfg = _cfg()
    quote = _quote(cfg)
    rid_a = led.reserve(quote)
    led.mark_dispatched(rid_a)
    led.retain_ambiguous(rid_a, reason="dropped after accept")
    rep0 = ur.project_usage(led, ur.UsageQuery())
    row0 = rep0["detail"]["attempts"][0]
    assert row0["status"] == "ambiguous_retained"
    assert rep0["coverage"]["missing"] == 1

    res = led.apply_receipt_correction({
        "source_id": "late_receipt", "sequence": 1, "version": 1,
        "reservation_id": rid_a, "actual_micro_usd": 1500})
    assert res["status"] == "applied"
    rep = ur.project_usage(led, ur.UsageQuery())
    row = rep["detail"]["attempts"][0]
    assert row["status"] == "settled"
    assert row["usage_status"] == "complete"
    assert row["token_evidence"] == "exact"
    assert row["cost"]["actual_micro_usd"] == 1500
    assert row["cost"]["retained_liability_micro_usd"] == 0
    assert row["cost"]["amount_source"] == "provider_corrected"
    money = row["money_evidence"]
    assert money["arithmetic"]["total_micro_usd"] == 1500
    assert money["arithmetic"]["correction_source"] == "late_receipt"
    assert rep["coverage"]["complete"] == 1
    assert rep["coverage"]["missing"] == 0


def test_f06_monotonicity_scoped_per_target(tmp_path):
    led, path, cfg, rid_a, rid_b = _two_settled(tmp_path, name="f06m")
    # version=2 on entry A must not reject version=1 on entry B.
    res_a = led.apply_receipt_correction({
        "source_id": "sA", "sequence": 1, "version": 2,
        "reservation_id": rid_a, "actual_micro_usd": 1000})
    assert res_a["status"] == "applied"
    res_b = led.apply_receipt_correction({
        "source_id": "sA", "sequence": 1, "version": 1,
        "reservation_id": rid_b, "actual_micro_usd": 2000})
    assert res_b["status"] == "applied"
    # Older (version, sequence) on the same target: stale.
    stale_b = led.apply_receipt_correction({
        "source_id": "sA", "sequence": 2, "version": 0,
        "reservation_id": rid_b, "actual_micro_usd": 2100})
    assert stale_b["status"] == "stale"
    stale_a = led.apply_receipt_correction({
        "source_id": "sA", "sequence": 2, "version": 1,
        "reservation_id": rid_a, "actual_micro_usd": 1100})
    assert stale_a["status"] == "stale"
    # Equal version, older sequence: stale.
    stale_seq = led.apply_receipt_correction({
        "source_id": "sA", "sequence": 0, "version": 1,
        "reservation_id": rid_b, "actual_micro_usd": 2200})
    assert stale_seq["status"] == "stale"
    # Same (version, sequence) with different content: conflict (not applied).
    con = led.apply_receipt_correction({
        "source_id": "sA", "sequence": 1, "version": 2,
        "reservation_id": rid_a, "actual_micro_usd": 1300})
    assert con["status"] == "conflict"
    # WP9619-R1-F01: a version bump with a reset sequence is a new tuple and
    # must apply, not be rejected as a sequence-only conflict.
    bumped = led.apply_receipt_correction({
        "source_id": "sA", "sequence": 1, "version": 3,
        "reservation_id": rid_a, "actual_micro_usd": 1300})
    assert bumped["status"] == "applied"


# ================================================== WP9619-R1-F01 (Repair 2)


def _row_for(rep, rid):
    for row in rep["detail"]["attempts"]:
        if row.get("reservation_id") == rid:
            return row
    raise AssertionError(f"no attempt row for reservation {rid}")


def _apply_chain(led, rid, chain):
    for version, sequence, micro in chain:
        res = led.apply_receipt_correction({
            "source_id": "srcA", "version": version, "sequence": sequence,
            "reservation_id": rid, "actual_micro_usd": micro})
        assert res["status"] == "applied"


def test_r1f01_repro1_tuple_chain_all_applied(tmp_path):
    # Exact repro 1: (1, 10) -> (2, 1) -> (2, 2) must all apply; the old
    # component-max bookkeeping falsely rejected (2, 2) as "stale".
    led, path, cfg, rid_a, _ = _two_settled(tmp_path, name="f06r1")
    _apply_chain(led, rid_a, ((1, 10, 2000), (2, 1, 2100), (2, 2, 2200)))
    rep = ur.project_usage(led, ur.UsageQuery())
    assert len(rep["detail"]["adjustments"]) == 3
    row = _row_for(rep, rid_a)
    assert row["cost"]["actual_micro_usd"] == 2200
    assert row["money_evidence"]["amount_source"] == "provider_corrected"
    assert row["money_evidence"]["arithmetic"]["total_micro_usd"] == 2200
    assert row["cost"]["retained_liability_micro_usd"] == 0


def test_r1f01_repro2_version_bump_reset_sequence_applies(tmp_path):
    # Exact repro 2: (1, 1) -> (2, 1) is a legitimate version bump with a
    # reset sequence, never a sequence-only "conflict".
    led, path, cfg, rid_a, _ = _two_settled(tmp_path, name="f06r2")
    first = led.apply_receipt_correction({
        "source_id": "srcA", "version": 1, "sequence": 1,
        "reservation_id": rid_a, "actual_micro_usd": 1000})
    assert first["status"] == "applied"
    bump = led.apply_receipt_correction({
        "source_id": "srcA", "version": 2, "sequence": 1,
        "reservation_id": rid_a, "actual_micro_usd": 1100})
    assert bump["status"] == "applied"
    rep = ur.project_usage(led, ur.UsageQuery())
    row = _row_for(rep, rid_a)
    assert row["cost"]["actual_micro_usd"] == 1100
    assert row["money_evidence"]["amount_source"] == "provider_corrected"
    assert row["money_evidence"]["arithmetic"]["total_micro_usd"] == 1100


def test_r1f01_ordering_stale_duplicate_conflict_after_chain(tmp_path):
    # After (1, 10) -> (2, 1) -> (2, 2): tuple ordering, exact-tuple
    # duplicate/conflict and historical replay/tamper are all true no-ops.
    led, path, cfg, rid_a, _ = _two_settled(tmp_path, name="f06r1b")
    _apply_chain(led, rid_a, ((1, 10, 2000), (2, 1, 2100), (2, 2, 2200)))
    bytes1 = path.read_bytes()
    rev1 = led.ledger_revision()
    base = {"source_id": "srcA", "reservation_id": rid_a}

    # Same version, lower sequence: stale with latest tuple reported.
    st = led.apply_receipt_correction(
        dict(base, version=2, sequence=0, actual_micro_usd=2050))
    assert st["status"] == "stale"
    assert st["latest_version"] == 2
    assert st["latest_sequence"] == 2
    # Lower version with a higher sequence than the historical (1, 10):
    # still stale under exact tuple ordering.
    st2 = led.apply_receipt_correction(
        dict(base, version=1, sequence=11, actual_micro_usd=2050))
    assert st2["status"] == "stale"
    # Identical replay of the current tuple: duplicate.
    dup = led.apply_receipt_correction(
        dict(base, version=2, sequence=2, actual_micro_usd=2200))
    assert dup["status"] == "duplicate"
    # Differing content for the exact same tuple: conflict.
    con = led.apply_receipt_correction(
        dict(base, version=2, sequence=2, actual_micro_usd=2300))
    assert con["status"] == "conflict"
    # Historical replay of the applied (1, 10): duplicate, never re-applied.
    hist = led.apply_receipt_correction(
        dict(base, version=1, sequence=10, actual_micro_usd=2000))
    assert hist["status"] == "duplicate"
    # Historical tamper of (1, 10): conflict, never re-applied.
    tamper = led.apply_receipt_correction(
        dict(base, version=1, sequence=10, actual_micro_usd=9999))
    assert tamper["status"] == "conflict"
    # Every outcome above is a true no-op: bytes and revision unchanged.
    assert path.read_bytes() == bytes1
    assert led.ledger_revision() == rev1


def test_r1f01_cross_target_independence(tmp_path):
    # A high tuple (2, 10) on target e1 must never make (1, n) on target e2
    # stale: monotonicity is scoped per (source_id, target_entry_id).
    led, path, cfg, rid_a, rid_b = _two_settled(tmp_path, name="f06r1c")
    hi = led.apply_receipt_correction({
        "source_id": "srcA", "version": 2, "sequence": 10,
        "reservation_id": rid_a, "actual_micro_usd": 5000})
    assert hi["status"] == "applied"
    one = led.apply_receipt_correction({
        "source_id": "srcA", "version": 1, "sequence": 1,
        "reservation_id": rid_b, "actual_micro_usd": 100})
    assert one["status"] == "applied"
    two = led.apply_receipt_correction({
        "source_id": "srcA", "version": 1, "sequence": 2,
        "reservation_id": rid_b, "actual_micro_usd": 200})
    assert two["status"] == "applied"
    rep = ur.project_usage(led, ur.UsageQuery())
    assert _row_for(rep, rid_b)["cost"]["actual_micro_usd"] == 200


def test_r1f01_cross_source_conflict_true_noop(tmp_path):
    # A different source on the same target stays a conflict no-op even
    # though its own tuple would not be stale.
    led, path, cfg, rid_a, _ = _two_settled(tmp_path, name="f06r1d")
    res = led.apply_receipt_correction({
        "source_id": "srcA", "version": 1, "sequence": 1,
        "reservation_id": rid_a, "actual_micro_usd": 1000})
    assert res["status"] == "applied"
    bytes1 = path.read_bytes()
    rev1 = led.ledger_revision()
    con = led.apply_receipt_correction({
        "source_id": "srcB", "version": 1, "sequence": 1,
        "reservation_id": rid_a, "actual_micro_usd": 1500})
    assert con["status"] == "conflict"
    assert path.read_bytes() == bytes1
    assert led.ledger_revision() == rev1


def test_r1f01_negative_micro_usd_rejected_true_noop(tmp_path):
    # Invalid amounts raise BillingError without touching durable state.
    led, path, cfg, rid_a, _ = _two_settled(tmp_path, name="f06r1e")
    bytes0 = path.read_bytes()
    rev0 = led.ledger_revision()
    with pytest.raises(billing.BillingError):
        led.apply_receipt_correction({
            "source_id": "srcA", "version": 1, "sequence": 1,
            "reservation_id": rid_a, "actual_micro_usd": -1})
    with pytest.raises(billing.BillingError):
        led.apply_receipt_correction({
            "source_id": "srcA", "version": 1, "sequence": 1,
            "reservation_id": rid_a, "actual_micro_usd": "not-an-int"})
    assert path.read_bytes() == bytes0
    assert led.ledger_revision() == rev0


def test_r1f01_multistep_correction_keeps_complete_evidence(tmp_path):
    # ambiguous_retained -> (1, 10) -> (2, 1) -> (2, 2): the final effective
    # state stays complete/provider_corrected with zero retained liability.
    path = tmp_path / "f06r1f.json"
    led = billing.BillingLedger(
        path, root_task_id="t_f06r1f", max_cost_usd=0.0)
    cfg = _cfg()
    rid_a = led.reserve(_quote(cfg))
    led.mark_dispatched(rid_a)
    led.retain_ambiguous(rid_a, reason="dropped after accept")
    _apply_chain(led, rid_a, ((1, 10, 1000), (2, 1, 1100), (2, 2, 1200)))
    rep = ur.project_usage(led, ur.UsageQuery())
    row = rep["detail"]["attempts"][0]
    assert row["status"] == "settled"
    assert row["usage_status"] == "complete"
    assert row["cost"]["actual_micro_usd"] == 1200
    assert row["cost"]["amount_source"] == "provider_corrected"
    assert row["cost"]["retained_liability_micro_usd"] == 0
    assert rep["coverage"]["complete"] == 1
    assert rep["coverage"]["missing"] == 0
    assert row["money_evidence"]["arithmetic"]["total_micro_usd"] == 1200
    assert row["money_evidence"]["arithmetic"]["correction_source"] == "srcA"


# ============================================================ WP9619-F07


def test_f07_settle_persists_provider_total(ledger):
    rid, quote, cost, entry = _settle(ledger, _cfg(), dict(R7_USAGE))
    assert entry["provider_total_tokens"] == 1200
    rep = ur.project_usage(ledger, ur.UsageQuery())
    row = rep["detail"]["attempts"][0]
    assert row["tokens"]["provider_total"] == 1200


def test_f07_settle_persists_effective_post_requote_tier(tmp_path):
    path = tmp_path / "tier.json"
    led = billing.BillingLedger(
        path, root_task_id="t_f07", max_cost_usd=0.0)
    cfg = _cfg()
    q_std = _quote(cfg)
    assert q_std.context_tier == "standard"
    # Actual prompt crossed to the long-context tier: requote at real rates.
    q_long = billing.Quote(**{
        **q_std.to_dict(),
        "context_tier": "long_context",
        "input_per_mtok": 4.0,
        "output_per_mtok": 12.0,
        "cached_per_mtok": 1.0,
    })
    # 600*4 + 400*1 + 200*12 = 2400 + 400 + 2400 = 5200 micro-USD.
    cost = billing.compute_actual_cost(q_long, dict(R7_USAGE))
    assert cost.actual_micro_usd == 5200

    rid = led.reserve(q_std)
    led.mark_dispatched(rid)
    entry = led.settle(rid, cost, effective_quote=q_long.to_dict())
    assert entry["context_tier"] == "long_context"
    assert entry["actual_micro_usd"] == 5200
    money = entry["money_evidence"]
    assert money["context_tier"] == "long_context"
    assert money["prices"]["input_per_mtok"] == "4.000000"
    assert money["prices"]["output_per_mtok"] == "12.000000"
    assert money["context_tier_basis"] == "settlement_quote"

    # Without an effective quote, the reservation quote tier is persisted.
    rid2 = led.reserve(q_std)
    led.mark_dispatched(rid2)
    cost2 = billing.compute_actual_cost(q_std, dict(R7_USAGE))
    entry2 = led.settle(rid2, cost2)
    assert entry2["context_tier"] == "standard"
    assert entry2["money_evidence"]["prices"]["input_per_mtok"] == "2.000000"
    assert entry2["money_evidence"]["context_tier_basis"] == "reservation_quote"


def test_f07_attempt_row_preserves_missing_components(ledger):
    # Input-only attempt: the absent completion must stay None, never 0.
    rid = ledger.reserve(_quote(_cfg()))
    ledger.mark_dispatched(rid)
    cost = billing.compute_actual_cost(
        _quote(_cfg()), {"prompt_tokens": 1000})
    ledger.settle(rid, cost)
    rep = ur.project_usage(ledger, ur.UsageQuery())
    row = rep["detail"]["attempts"][0]
    assert row["tokens"]["prompt"] == 1000
    assert row["tokens"]["completion"] is None
    assert row["usage_status"] == "partial"
    # Field-level evidence is retained on the row.
    assert row["money_evidence"]["usage_evidence"]["components"]


# ============================================================ WP9619-F08


def test_f08_safe_id_rejects_traversal_and_path_chars():
    for bad in ("../../etc/passwd", "..", ".", "../outside", "a/b",
                "a\\b", ""):
        with pytest.raises(ur.UsageAuthorizationError):
            ur._safe_id(bad)
    assert ur._safe_id("proj_a") == "proj_a"
    assert ur._safe_id("task-1.2_x") == "task-1.2_x"


def test_f08_resolve_project_ledger_traversal_rejected(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    billing.create_task_ledger(
        "task_ok",
        ledger_path=root / ".pedacito" / "billing" / "task_ok.json")
    led = ur.resolve_project_ledger(root, root_task_id="task_ok")
    assert led.ledger_path.exists()
    with pytest.raises(ur.UsageAuthorizationError):
        ur.resolve_project_ledger(root, root_task_id="../../etc/passwd")
    with pytest.raises(ur.UsageAuthorizationError):
        ur.resolve_project_ledger(root, project_id="../outside")


def test_f08_symlinked_billing_dir_refused(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    state_dir = instance_paths.project_state_dir(root)
    state_dir.mkdir(parents=True, exist_ok=True)
    billing_dir = state_dir / "billing"
    # Redirect the billing dir to an outside location via symlink.
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "project_victim.json").write_text(json.dumps({
        "root_task_id": "victim", "entries": []}), encoding="utf-8")
    os.symlink(outside, billing_dir)
    with pytest.raises(ur.UsageAuthorizationError):
        ur.resolve_project_ledger(root, project_id="victim")
    # Traversal through the symlink stays refused as well.
    with pytest.raises(ur.UsageAuthorizationError):
        ur.resolve_project_ledger(root, root_task_id="../../etc/passwd")


def test_f08_csv_scrubbed_and_injection_guarded(tmp_path):
    led = billing.BillingLedger(
        tmp_path / "csv.json", root_task_id="t_f08", max_cost_usd=0.0)
    _settle(led, _cfg(), dict(R7_USAGE),
            actor="sk-secret1234567890abcd")
    rep = ur.project_usage(led, ur.UsageQuery())
    csv_text = ur.export_usage_csv(rep)
    assert "sk-secret1234567890abcd" not in csv_text
    assert "[redacted]" in csv_text
    # Exact numeric strings preserved.
    assert "3000" in csv_text
    # Leading-newline formula injection guarded.
    guarded = ur._csv_cell("\n=CMD('calc')")
    assert guarded.startswith("'")
    assert ur._csv_cell("\t+danger") .startswith("'")
    assert ur._csv_cell("3000") == 3000 or ur._csv_cell("3000") == "3000"


def test_f08_aggregate_redacts_vectors_and_totals_across_ledgers(tmp_path):
    cfg = _cfg()
    l1 = billing.create_task_ledger(
        "agg1", ledger_path=tmp_path / "agg1.json", project_id="proj_a")
    l2 = billing.create_task_ledger(
        "agg2", ledger_path=tmp_path / "agg2.json", project_id="proj_a")
    for led in (l1, l2):
        _settle(led, cfg, dict(R7_USAGE))
    rep = ur.aggregate_usage([l1, l2], ur.UsageQuery())
    # Revision vector uses safe basenames, never raw private paths.
    assert rep["identity"]["revision_consistent"] is True
    for key in rep["identity"]["revision_vector"]:
        assert "/" not in key
        assert os.sep not in key
        assert str(tmp_path) not in key
        assert key.endswith(".json")
    # Summary/rule counters aggregate across BOTH ledgers.
    assert rep["summary"]["known_cost"]["amount_micro_usd"] == 6000
    assert rep["rule_counters"]["counters"][
        "cumulative_settled_spend"]["value_micro_usd"] == 6000
    # Rollups computed across ledgers, not empty.
    rollups = rep["detail"]["rollups"]
    assert rollups
    total_settled = sum(
        bucket["settled_micro_usd"]
        for bucket in rollups["by_session"].values())
    assert total_settled == 6000
    # Exported JSON never leaks the absolute ledger paths.
    exported = ur.export_usage_json(rep)
    assert str(tmp_path) not in exported
    assert str(l1.ledger_path) not in exported


# ============================================================ WP9619-F09


def test_f09_tree_scope_discovers_transitive_grandchildren(tmp_path):
    led = billing.BillingLedger(
        tmp_path / "tree.json", root_task_id="task_tree", max_cost_usd=0.0)
    cfg = _cfg()
    usage = {"prompt_tokens": 100, "completion_tokens": 50}
    # Coordinator: root task with empty child_id.
    _settle(led, cfg, usage, root_task_id="rootA", child_id="")
    # Worker directly under the root.
    _settle(led, cfg, usage, root_task_id="rootA", child_id="w1",
            parent_task_id="rootA")
    # Retry sharing child_id w1 (multiple attempts per child preserved).
    _settle(led, cfg, usage, root_task_id="rootA", child_id="w1",
            parent_task_id="rootA", retry_of="w1")
    # Transitive grandchild linked only via parent_task_id == worker child.
    _settle(led, cfg, usage, child_id="g1", parent_task_id="w1")
    # Unrelated subtree stays out.
    _settle(led, cfg, usage, root_task_id="other", child_id="o1")

    rep = ur.project_usage(
        led, ur.UsageQuery(scope="tree", root_task_id="rootA"))
    child_ids = sorted({str(r.get("child_id") or "")
                        for r in rep["detail"]["attempts"]})
    assert child_ids == ["", "g1", "w1"]
    w1_rows = [r for r in rep["detail"]["attempts"]
               if r.get("child_id") == "w1"]
    assert len(w1_rows) == 2  # retry attempt preserved
    lineage = rep["detail"]["lineage"]
    assert "w1" in lineage["descendant_children"]
    assert "g1" in lineage["descendant_children"]
    assert "g1" in lineage["grandchildren"]
    assert len(lineage["attempts_by_child"].get("w1", [])) == 2


def test_f09_lineage_seeds_from_root_parent_links():
    # _lineage must find descendants even when the root coordinator has
    # child_id == "" (frontier seeded from parent links, not child links).
    rows = [
        {"child_id": "", "parent_task_id": "", "root_task_id": "rootA",
         "entry_id": "e0", "token_evidence": "exact"},
        {"child_id": "w1", "parent_task_id": "rootA",
         "root_task_id": "rootA", "entry_id": "e1",
         "token_evidence": "exact"},
        {"child_id": "g1", "parent_task_id": "w1", "root_task_id": "rootA",
         "entry_id": "e2", "token_evidence": "exact"},
    ]
    lineage = ur._lineage(rows, "rootA")
    assert "w1" in lineage["descendant_children"]
    assert "g1" in lineage["descendant_children"]
    assert "g1" in lineage["grandchildren"]
    assert not lineage["cycles"]


# ============================================================ WP9619-F11


def test_f11_explicit_nonmatching_ids_stay_account_only(ledger):
    _settle(ledger, _cfg(), dict(R7_USAGE), attempt_id="att_local")
    rep = ur.project_usage(ledger, ur.UsageQuery())
    charges = [{
        "charge_id": "unrelated_acct",
        "attempt_id": "foreign_attempt_999",
        "micro_usd": 3000,
    }]
    cmp = ur.compare_statement(rep, charges)
    assert cmp["matched"] == []
    assert cmp["differing"] == []
    assert len(cmp["account_only"]) == 1
    assert cmp["account_only"][0]["attempt_id"] == "foreign_attempt_999"
    assert len(cmp["unmatched_ledger"]) == 1

    # Amount fallback still applies when no explicit IDs are present.
    cmp2 = ur.compare_statement(
        rep, [{"charge_id": "c2", "micro_usd": 3000}])
    assert len(cmp2["matched"]) == 1
    assert cmp2["account_only"] == []

    # Explicit reservation_id mismatch also stays account_only.
    cmp3 = ur.compare_statement(
        rep, [{"charge_id": "c3", "reservation_id": "res_foreign",
               "micro_usd": 3000}])
    assert cmp3["matched"] == []
    assert len(cmp3["account_only"]) == 1


# ============================================================ WP9619-F13


class _SseResp:
    def __init__(self, lines):
        self._lines = lines

    def iter_lines(self, decode_unicode=False):
        yield from self._lines


def test_f13_anthropic_sse_final_observation_confirms_usage():
    from pedacito import transport_anthropic as ta
    lines = [
        'data: {"type":"message_start","message":{"usage":'
        '{"input_tokens":100,"cache_read_input_tokens":30}}}',
        'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},'
        '"usage":{"output_tokens":20}}',
        'data: {"type":"message_stop"}',
    ]
    got = ta.parse_sse_stream(_SseResp(lines))
    tracking = got["usage_tracking"]
    assert tracking["settled"] is True
    assert tracking["basis"] == "final_observation"
    assert tracking["duplicate_finals"] == 0
    assert tracking["provisional_observations"] == 0


def test_f13_anthropic_sse_interrupted_stream_no_final():
    from pedacito import transport_anthropic as ta
    # Stream ends without message_stop: no final observation is ever made.
    lines = [
        'data: {"type":"message_start","message":{"usage":'
        '{"input_tokens":100}}}',
        'data: {"type":"message_delta","delta":{},"usage":'
        '{"output_tokens":20}}',
    ]
    got = ta.parse_sse_stream(_SseResp(lines))
    tracking = got["usage_tracking"]
    assert tracking["basis"] != "final_observation"


def test_f13_responses_sse_duplicate_finals_counted():
    from pedacito import transport_openai as to
    usage = {"input_tokens": 100, "output_tokens": 50, "total_tokens": 150}
    done = ('data: {"type":"response.completed","response":{"id":"resp_1",'
            '"status":"completed","usage":' + json.dumps(usage) + "}}")
    lines = [done, done, "data: [DONE]"]
    got = to.parse_sse_stream(_SseResp(lines))
    tracking = got["usage_tracking"]
    assert tracking["settled"] is True
    assert tracking["duplicate_finals"] == 1
    assert tracking["usage"] == usage


# ------------------------------------------------- client-level streaming


class _StreamHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_POST(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            length = 0
        if length > 0:
            self.rfile.read(length)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        chunks = [
            {"id": "c1", "object": "chat.completion.chunk",
             "choices": [{"index": 0,
                          "delta": {"content": "Hel"},
                          "finish_reason": None}]},
            {"id": "c1", "object": "chat.completion.chunk",
             "choices": [{"index": 0,
                          "delta": {"content": "lo"},
                          "finish_reason": "stop"}]},
            {"id": "c1", "object": "chat.completion.chunk",
             "choices": [{"index": 0, "delta": {}}],
             "usage": {"prompt_tokens": 100, "completion_tokens": 50,
                       "total_tokens": 150}},
        ]
        for chunk in chunks:
            self.wfile.write(b"data: " + json.dumps(chunk).encode() + b"\n\n")
        self.wfile.write(b"data: [DONE]\n\n")
        self.close_connection = True


def test_f13_streamed_client_carries_usage_tracking(tmp_path):
    from pedacito.llm import LLMClient
    from pedacito.local_server import LocalHTTPServer

    srv = LocalHTTPServer(("127.0.0.1", 0), _StreamHandler)
    thread = threading.Thread(
        target=srv.serve_forever, kwargs={"poll_interval": 0.05},
        daemon=True)
    thread.start()
    try:
        port = srv.server_address[1]
        cfg = _cfg()
        cfg.base_url = f"http://127.0.0.1:{port}/v1"
        cfg.api_key = "sk-mock-wp9619-000000000000"
        client = LLMClient(cfg)
        records: list[dict] = []
        client.on_call = records.append
        out = client.chat([{"role": "user", "content": "hi"}], 100,
                          stream=True)
        assert "Hello" in out or out
        assert records
        tracking = records[-1].get("stream_usage_tracking")
        assert tracking is not None
        assert tracking["settled"] is True
        assert tracking["basis"] == "final_observation"
        # Provisional mid-stream frames never book as confirmed finals.
        assert tracking["duplicate_finals"] == 0
    finally:
        srv.shutdown()
        srv.server_close()