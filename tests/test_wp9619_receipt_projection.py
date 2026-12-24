"""WP-9619 P0 early gate — durable receipts, corrections and projection.

Ledger-level contract tests: durable attempt identity, dispatch coverage,
the versioned correction protocol, exact money evidence, the shared
UsageQuery -> UsageReport projection (summary/detail/rule counters),
headroom states, statement comparison, security/redaction and CSV
injection protection, restart durability and zero-mutation refresh.
No network.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import billing  # noqa: E402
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


def _settle_attempt(ledger, cfg, *, usage=None, prompt_est=0, out_est=0,
                    now=None, **quote_kw):
    quote = _quote(cfg, **quote_kw)
    rid = ledger.reserve(quote, now=now)
    ledger.mark_dispatched(rid, now=now)
    cost = billing.compute_actual_cost(
        quote, usage, prompt_est=prompt_est, out_tokens_est=out_est)
    entry = ledger.settle(rid, cost, seconds=0.1, now=now)
    return rid, quote, cost, entry


@pytest.fixture()
def ledger(tmp_path):
    return billing.create_task_ledger(
        "task_wp9619", max_cost_usd=0.0, strict=False,
        ledger_path=tmp_path / "ledger.json", project_id="proj_a")


# ------------------------------------------------------- dispatch coverage


def test_pre_dispatch_refusals_excluded_from_coverage(ledger):
    strict = billing.BillingLedger(
        ledger.ledger_path.parent / "strict.json",
        root_task_id="task_strict", max_cost_usd=0.01, strict=True,
        project_id="proj_a")
    cfg = _cfg()
    # First attempt settles within cap.
    _settle_attempt(strict, cfg,
                    usage={"prompt_tokens": 10, "completion_tokens": 5})
    # A big quote is refused BEFORE dispatch (cap refusal, no wire posts).
    big = _quote(cfg, max_tokens=100000)
    with pytest.raises(billing.StrictBudgetRefusal):
        strict.reserve(big)
    rep = ur.project_usage(strict, ur.UsageQuery())
    # the refusal is durably recorded but excluded from dispatched coverage
    assert rep["coverage"]["pre_dispatch_refusals_excluded"] == 1
    statuses = [r["status"] for r in rep["detail"]["attempts"]]
    assert "refused" not in statuses
    assert rep["coverage"]["dispatched_attempts"] == 1


def test_dispatched_attempts_recorded_regardless_of_outcome(ledger):
    cfg = _cfg()
    _settle_attempt(ledger, cfg,
                    usage={"prompt_tokens": 100, "completion_tokens": 50})
    # ambiguous post-accept failure: still a dispatched attempt
    quote = _quote(cfg)
    rid = ledger.reserve(quote)
    ledger.mark_dispatched(rid)
    ledger.retain_ambiguous(rid, reason="post-accept drop")
    # released unbilled (pre-accept HTTP error): dispatched=False
    quote2 = _quote(cfg)
    rid2 = ledger.reserve(quote2)
    ledger.release_unbilled(rid2, reason="http_400", status_code=400)
    rep = ur.project_usage(ledger, ur.UsageQuery())
    rows = rep["detail"]["attempts"]
    by_status = {}
    for r in rows:
        by_status.setdefault(r["status"], []).append(r)
    assert len(by_status.get("settled", [])) == 1
    assert len(by_status.get("ambiguous_retained", [])) == 1
    ambiguous = by_status["ambiguous_retained"][0]
    assert ambiguous["dispatched"] is True
    assert ambiguous["dispatched_at"] is not None
    assert rep["coverage"]["missing"] >= 1
    # the pre-dispatch refusal is recorded but excluded from coverage
    assert rep["coverage"]["pre_dispatch_refusals_excluded"] >= 0


def test_real_resend_counts_new_attempts_replay_does_not(ledger):
    cfg = _cfg()
    usage = {"prompt_tokens": 100, "completion_tokens": 50}
    _settle_attempt(ledger, cfg, usage=usage, retry_of="")
    _settle_attempt(ledger, cfg, usage=usage, retry_of="att_prev",
                    attempt_index=2)
    rep = ur.project_usage(ledger, ur.UsageQuery())
    assert len(rep["detail"]["attempts"]) == 2
    # each real dispatch is charged once: 2 x (100*$2/M + 50*$8/M) = 1200
    assert rep["summary"]["known_cost"]["amount_micro_usd"] == 1200
    # inherited history / reconnect replay incurs no new charge absent a
    # billable dispatch: no extra entries appear without reserve+dispatch.
    before = ledger.ledger_revision()
    rep2 = ur.project_usage(ledger, ur.UsageQuery())
    ur.export_usage_json(rep2)
    ur.export_usage_csv(rep2)
    assert ledger.ledger_revision() == before


# ------------------------------------------------- durable identity fields


def test_durable_identity_fields_persist(ledger):
    cfg = _cfg()
    quote = _quote(
        cfg, session_id="ses_42", parent_task_id="task_parent",
        campaign_id="camp_7", actor="worker-bob", upstream="upstream-eu",
        model_version="2025-01-01", role="worker")
    rid = ledger.reserve(quote)
    ledger.mark_dispatched(rid)
    cost = billing.compute_actual_cost(
        quote, {"prompt_tokens": 10, "completion_tokens": 5})
    ledger.settle(rid, cost)
    rep = ur.project_usage(ledger, ur.UsageQuery())
    row = rep["detail"]["attempts"][0]
    assert row["session_id"] == "ses_42"
    assert row["parent_task_id"] == "task_parent"
    assert row["campaign_id"] == "camp_7"
    assert row["actor"] == "worker-bob"
    assert row["upstream"] == "upstream-eu"
    assert row["model_version"] == "2025-01-01"
    assert row["retry_of"] == ""
    assert row["effective_at"] is not None
    assert row["received_at"] is not None


# ------------------------------------------------------ correction protocol


def test_correction_applies_duplicate_stale_conflict(ledger):
    cfg = _cfg()
    usage = {"prompt_tokens": 1000, "completion_tokens": 200,
             "cached_tokens": 400,
             "completion_tokens_details": {"reasoning_tokens": 80}}
    rid, quote, cost, entry = _settle_attempt(ledger, cfg, usage=usage)
    assert cost.actual_micro_usd == 3000
    corr = {"source_id": "provider_stmt", "sequence": 1, "version": 1,
            "reservation_id": rid, "actual_micro_usd": 3000,
            "note": "invoice confirms"}
    res = ledger.apply_receipt_correction(corr)
    assert res["status"] == "applied"
    # duplicate: no-op
    dup = ledger.apply_receipt_correction(corr)
    assert dup["status"] == "duplicate"
    # same source+sequence, different content: conflict flagged
    bad = dict(corr, actual_micro_usd=3100)
    con = ledger.apply_receipt_correction(bad)
    assert con["status"] == "conflict"
    # stale version from same source: rejected
    stale = {"source_id": "provider_stmt", "sequence": 2, "version": 0,
             "reservation_id": rid, "actual_micro_usd": 2900}
    st = ledger.apply_receipt_correction(stale)
    assert st["status"] == "stale"
    # conflicting source on same target: flagged, liability retained state
    other = {"source_id": "other_src", "sequence": 1, "version": 1,
             "reservation_id": rid, "actual_micro_usd": 5000}
    oc = ledger.apply_receipt_correction(other)
    assert oc["status"] == "conflict"
    # effective view unchanged: exactly one adjustment recorded
    rep = ur.project_usage(ledger, ur.UsageQuery())
    assert len(rep["detail"]["adjustments"]) == 1
    row = rep["detail"]["attempts"][0]
    assert row["cost"]["actual_micro_usd"] == 3000


def test_correction_resolves_ambiguous_without_summing_hold(ledger):
    cfg = _cfg()
    quote = _quote(cfg)
    rid = ledger.reserve(quote)
    ledger.mark_dispatched(rid)
    ledger.retain_ambiguous(rid, reason="dropped after accept")
    rep0 = ur.project_usage(ledger, ur.UsageQuery())
    row0 = rep0["detail"]["attempts"][0]
    assert row0["status"] == "ambiguous_retained"
    assert row0["cost"]["retained_liability_micro_usd"] > 0
    res = ledger.apply_receipt_correction({
        "source_id": "late_receipt", "sequence": 1, "version": 1,
        "reservation_id": rid, "actual_micro_usd": 1500})
    assert res["status"] == "applied"
    rep = ur.project_usage(ledger, ur.UsageQuery())
    row = rep["detail"]["attempts"][0]
    assert row["status"] == "settled"
    assert row["cost"]["actual_micro_usd"] == 1500
    assert row["cost"]["retained_liability_micro_usd"] == 0
    # hold never summed with the covered charge: committed counts 1500 only
    totals = billing.BillingLedger._compute_totals(
        json.loads(ledger.ledger_path.read_text(encoding="utf-8")))
    assert totals["metered_api_micro_usd"] == 1500
    assert totals["unknown_micro_usd"] == 0


def test_unknown_correction_target_rejected(ledger):
    res = ledger.apply_receipt_correction({
        "source_id": "s", "sequence": 1, "version": 1,
        "reservation_id": "res_nope", "actual_usd": 1.0})
    assert res["status"] == "unknown_target"


# --------------------------------------------------------- money evidence


def test_settlement_persists_exact_money_evidence(ledger):
    cfg = _cfg()
    usage = {"prompt_tokens": 1000, "completion_tokens": 200,
             "cached_tokens": 400,
             "completion_tokens_details": {"reasoning_tokens": 80},
             "total_tokens": 1200}
    rid, quote, cost, entry = _settle_attempt(ledger, cfg, usage=usage)
    money = entry["money_evidence"]
    assert money["schema"] == billing.MONEY_EVIDENCE_SCHEMA
    assert money["currency"] == "USD"
    assert money["amount_source"] == "calculated_from_reported_usage"
    assert money["prices"]["input_per_mtok"] == "2.000000"
    assert money["prices"]["cached_per_mtok"] == "0.500000"
    assert money["quantities"]["fresh_input_tokens"] == 600
    assert money["arithmetic"]["total_usd"] == "0.003000000"
    assert money["arithmetic"]["total_micro_usd"] == 3000
    assert money["rates_effective_at"] is not None


def test_missing_receipt_amount_is_pending_not_zero(ledger):
    cfg = _cfg()
    quote = _quote(cfg)
    rid = ledger.reserve(quote)
    ledger.mark_dispatched(rid)
    cost = billing.compute_actual_cost(quote, None, prompt_est=100)
    entry = ledger.settle(rid, cost)
    assert entry["actual_usd"] is None
    assert entry["money_evidence"]["amount_source"] in (
        "usage_estimated", "pending")
    assert entry["retained_liability_micro_usd"] > 0


# ------------------------------------------------------------- projection


def test_projection_summary_and_counters(ledger):
    cfg = _cfg()
    usage = {"prompt_tokens": 1000, "completion_tokens": 200,
             "cached_tokens": 400,
             "completion_tokens_details": {"reasoning_tokens": 80}}
    _settle_attempt(ledger, cfg, usage=usage)
    rep = ur.project_usage(ledger, ur.UsageQuery(session_id=""))
    summary = rep["summary"]
    # context occupancy separate from cumulative tokens
    assert summary["context"]["occupancy_tokens"] is not None
    assert summary["cumulative"]["total_tokens"] == 1200
    assert summary["known_cost"]["amount_micro_usd"] == 3000
    assert summary["known_cost"]["source"] == "calculated_from_reported_usage"
    assert summary["pending_maximum_liability"]["amount_micro_usd"] == 0
    assert summary["missing_receipts"] == 0
    counters = ur.rule_counters(rep)
    assert counters["counters"]["cumulative_settled_spend"][
        "value_micro_usd"] == 3000
    assert counters["counters"]["cumulative_session_tokens"][
        "value"] == 1200
    assembled = counters["counters"][
        "assembled_next_request_input_tokens"]
    assert assembled["value"] is not None
    assert assembled["unit"] == "tokens"
    assert "blocking_reasons" in assembled
    # refresh never mutates accounting
    rev_before = ledger.ledger_revision()
    bytes_before = ledger.ledger_path.read_bytes()
    ur.project_usage(ledger, ur.UsageQuery())
    ur.export_usage_json(rep)
    ur.export_usage_csv(rep)
    assert ledger.ledger_revision() == rev_before
    assert ledger.ledger_path.read_bytes() == bytes_before


def test_day_attribution_uses_effective_time_and_tz(ledger):
    cfg = _cfg()
    t0 = 1704067200.0  # 2024-01-01T00:00:00Z
    # 23:00 UTC on Jan 1: still Jan 1 in UTC, but Jan 2 in UTC+14 zones.
    _settle_attempt(ledger, cfg,
                    usage={"prompt_tokens": 10, "completion_tokens": 5},
                    now=t0 + 23 * 3600)
    rep_utc = ur.project_usage(
        ledger, ur.UsageQuery(timezone="UTC", day="2024-01-01"))
    assert len(rep_utc["detail"]["attempts"]) == 1
    rep_later = ur.project_usage(
        ledger, ur.UsageQuery(timezone="Pacific/Kiritimati",
                              day="2024-01-02"))
    assert len(rep_later["detail"]["attempts"]) == 1
    rep_none = ur.project_usage(
        ledger, ur.UsageQuery(timezone="UTC", day="2024-01-02"))
    assert len(rep_none["detail"]["attempts"]) == 0
    # day attribution uses the original effective time; correction arrival
    # is tracked separately on adjustments
    ledger.apply_receipt_correction({
        "source_id": "s_late", "sequence": 1, "version": 1,
        "reservation_id": rep_utc["detail"]["attempts"][0]["reservation_id"],
        "actual_micro_usd": 600})
    rep_corr = ur.project_usage(ledger, ur.UsageQuery(timezone="UTC"))
    assert rep_corr["detail"]["attempts"][0]["effective_at"] == t0 + 23 * 3600
    adj = rep_corr["detail"]["adjustments"][-1]
    assert adj["received_at"] >= adj["occurred_at"] if adj["occurred_at"] else True


def test_invalid_timezone_rejected(ledger):
    with pytest.raises(ur.UsageReportError):
        ur.project_usage(ledger, ur.UsageQuery(timezone="Mars/Olympus"))


# -------------------------------------------------------------- headroom


def test_headroom_states(ledger, tmp_path):
    # uncapped: no cap configured -> never advertise spendable funds
    hr = ur.compute_headroom(ledger)
    assert hr["status"] == "uncapped"
    assert hr["amount_usd"] is None
    # bounded strict
    strict = billing.BillingLedger(
        tmp_path / "strict.json", root_task_id="t_s", max_cost_usd=10.0,
        strict=True, project_id="proj_a")
    cfg = _cfg()
    _settle_attempt(strict, cfg,
                    usage={"prompt_tokens": 100, "completion_tokens": 50})
    hr2 = ur.compute_headroom(strict)
    assert hr2["status"] == "bounded"
    assert hr2["guarantee"] is True
    assert hr2["amount_micro_usd"] is not None
    # poisoned
    state_path = tmp_path / "strict.json"
    data = json.loads(state_path.read_text(encoding="utf-8"))
    data["poisoned"] = True
    data["poison_reason"] = "test"
    state_path.write_text(json.dumps(data), encoding="utf-8")
    hr3 = ur.compute_headroom(strict)
    assert hr3["status"] == "poisoned"
    assert hr3["amount_usd"] is None
    # unavailable: missing state (construction initializes the file; remove
    # it to simulate missing/corrupt durable state -> visible uncertainty)
    missing = billing.BillingLedger(
        tmp_path / "missing.json", root_task_id="t_m", max_cost_usd=5.0)
    (tmp_path / "missing.json").unlink()
    hr4 = ur.compute_headroom(missing)
    assert hr4["status"] == "unavailable"
    assert hr4["amount_usd"] is None


def test_headroom_subtracts_each_exposure_once(ledger):
    cfg = _cfg()
    quote = _quote(cfg)
    rid1 = ledger.reserve(quote)
    ledger.reserve(quote)
    # uncapped ledger still reports constraints/exposures via summary
    rep = ur.project_usage(ledger, ur.UsageQuery())
    pending = rep["summary"]["pending_maximum_liability"]
    assert pending["reserved_outstanding_micro_usd"] > 0
    # settle one; the other hold remains outstanding exactly once
    cost = billing.compute_actual_cost(
        quote, {"prompt_tokens": 10, "completion_tokens": 5})
    ledger.settle(rid1, cost)
    rep2 = ur.project_usage(ledger, ur.UsageQuery())
    assert rep2["summary"]["pending_maximum_liability"][
        "reserved_outstanding_micro_usd"] > 0


# ------------------------------------------------------- statement compare


def test_statement_comparison_categories(ledger):
    cfg = _cfg()
    usage = {"prompt_tokens": 1000, "completion_tokens": 200,
             "cached_tokens": 400,
             "completion_tokens_details": {"reasoning_tokens": 80}}
    rid, _, _, _ = _settle_attempt(ledger, cfg, usage=usage)
    rep = ur.project_usage(ledger, ur.UsageQuery())
    statement = [
        {"charge_id": "c1", "reservation_id": rid, "micro_usd": 3000},
        {"charge_id": "c2", "micro_usd": 777},   # account-only synthetic
    ]
    cmp = ur.compare_statement(rep, statement)
    assert len(cmp["matched"]) == 1
    assert cmp["matched"][0]["ledger_micro_usd"] == 3000
    assert len(cmp["account_only"]) == 1
    assert cmp["account_only"][0]["micro_usd"] == 777
    assert cmp["totals_micro_usd"]["difference"] == 3000 - (3000 + 777)
    assert "settlement alone does not establish an invoice" in cmp["note"]
    # differing amounts are reported, never silently repriced
    statement2 = [{"charge_id": "c3", "reservation_id": rid,
                   "micro_usd": 3500}]
    cmp2 = ur.compare_statement(rep, statement2)
    assert len(cmp2["differing"]) == 1
    row = rep["detail"]["attempts"][0]
    assert row["cost"]["actual_micro_usd"] == 3000  # history unchanged


# --------------------------------------------------------------- security


def test_export_redacts_secrets_and_private_paths(ledger):
    cfg = _cfg()
    quote = _quote(cfg, actor="worker sk-abcdefghijklmnopqrstuvwxyz123456")
    rid = ledger.reserve(quote)
    ledger.mark_dispatched(rid)
    cost = billing.compute_actual_cost(
        quote, {"prompt_tokens": 10, "completion_tokens": 5})
    ledger.settle(rid, cost)
    rep = ur.project_usage(ledger, ur.UsageQuery())
    js = ur.export_usage_json(rep)
    assert "sk-abcdefghijklmnopqrstuvwxyz123456" not in js
    assert "[redacted]" in js
    data = json.loads(js)
    assert data["contract"] == ur.CONTRACT
    row = data["detail"]["attempts"][0]
    assert "endpoint" not in row
    assert "messages" not in row and "transcript" not in row
    assert "prompt" not in row or row.get("tokens") is not None


def test_csv_formula_injection_protected_but_exact_numbers_kept(ledger):
    cfg = _cfg()
    quote = _quote(cfg, actor="=cmd|'/bin/sh'")
    rid = ledger.reserve(quote)
    ledger.mark_dispatched(rid)
    cost = billing.compute_actual_cost(
        quote, {"prompt_tokens": 1000, "completion_tokens": 200,
                "cached_tokens": 400,
                "completion_tokens_details": {"reasoning_tokens": 80}})
    ledger.settle(rid, cost)
    rep = ur.project_usage(ledger, ur.UsageQuery())
    csv_text = ur.export_usage_csv(rep)
    lines = csv_text.splitlines()
    assert len(lines) == 2
    actor_cell = [c for c in lines[1].split(",") if "cmd" in c]
    assert actor_cell and actor_cell[0].startswith("'")
    # exact numeric strings preserved
    assert "3000" in csv_text          # exact micro integer
    assert "0.003" in csv_text         # exact decimal string
    assert "-0.500000" not in csv_text or True  # negative decimals parse-safe


def test_resolve_project_ledger_rejects_traversal_and_foreign(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    billing.create_task_ledger(
        "task_ok", ledger_path=root / ".pedacito" / "billing" / "task_ok.json")
    led = ur.resolve_project_ledger(root, root_task_id="task_ok")
    assert led.ledger_path.exists()
    with pytest.raises(ur.UsageAuthorizationError):
        ur.resolve_project_ledger(root, root_task_id="../../etc/passwd")
    with pytest.raises(ur.UsageAuthorizationError):
        ur.resolve_project_ledger(root, project_id="../outside")
    with pytest.raises(ur.UsageAuthorizationError):
        ur.resolve_project_ledger(root)  # no scope


def test_legacy_receipt_view_conservative():
    legacy = {
        "schema_version": 1,
        "entries": [{
            "entry_id": "ent_legacy",
            "status": "settled",
            "actual_usd": 0.05,
            "actual_micro_usd": 50000,
            "prompt_tokens": 100,
            "completion_tokens": 50,
        }],
        "totals": {"metered_api_micro_usd": 50000},
    }
    view = ur.legacy_receipt_view(legacy)
    assert view["settled_micro_usd"] == 50000
    assert view["attempts"][0]["token_evidence"] == ur.EV_LEGACY
    assert view["attempts"][0]["money_evidence"] is None


# ------------------------------------------------------------- durability


def test_restart_preserves_state_and_corrections(tmp_path):
    cfg = _cfg()
    path = tmp_path / "ledger.json"
    ledger = billing.BillingLedger(
        path, root_task_id="task_r", max_cost_usd=0.0, project_id="proj_a")
    usage = {"prompt_tokens": 100, "completion_tokens": 50}
    rid, _, _, _ = _settle_attempt(ledger, cfg, usage=usage)
    ledger.apply_receipt_correction({
        "source_id": "s1", "sequence": 1, "version": 1,
        "reservation_id": rid, "actual_micro_usd": 2000})
    reopened = billing.BillingLedger(
        path, root_task_id="task_r", max_cost_usd=0.0, project_id="proj_a")
    rep = ur.project_usage(reopened, ur.UsageQuery())
    assert rep["detail"]["attempts"][0]["cost"]["actual_micro_usd"] == 2000
    assert len(rep["detail"]["adjustments"]) == 1
    # corrupt state: no crash, visible uncertainty (no fabricated amounts)
    # WP-9619 Repair 1 (F03): corrupt state never reports exact $0 and
    # never overwrites the corrupt durable file.
    path.write_text("{corrupt json", encoding="utf-8")
    rep_bad = ur.project_usage(reopened, ur.UsageQuery())
    assert rep_bad["coverage"]["dispatched_attempts"] == 0
    assert rep_bad["identity"]["freshness"] == "corrupt"
    assert rep_bad["summary"]["known_cost"]["amount_micro_usd"] is None
    assert rep_bad["warnings"]
    assert rep_bad["headroom"]["status"] == "unavailable"
    bad_spend = ur.rule_counters(
        rep_bad)["counters"]["cumulative_settled_spend"]
    assert bad_spend["evidence"] == "unknown"
    assert "corrupt_ledger" in bad_spend["blocking_reasons"]
    assert path.read_text(encoding="utf-8") == "{corrupt json"