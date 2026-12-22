"""WP-9619 P0 campaign integration: lineage, evidence labels and shared reports."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import billing, campaign_cockpit as cockpit, session_ctx  # noqa: E402
from pedacito.campaign import CampaignRunner, CampaignPlan, WorkPackage  # noqa: E402
from pedacito.campaign_journal import (  # noqa: E402
    CampaignJournal, HandoffReport, make_journal_event_callback,
    make_journal_hook)
from pedacito.cli import dispatch  # noqa: E402
from pedacito.config import Config  # noqa: E402


def _cfg() -> Config:
    cfg = Config()
    cfg.base_url = "http://127.0.0.1:9999/v1"
    cfg.provider = "openai"
    cfg.model = "gpt-mock"
    cfg.tier = "hosted"
    cfg.active_tier = "hosted"
    cfg.active_profile = "mock"
    cfg.api_key = "sk-mock-wp9619-camp-000000000000"
    cfg.log_sessions = False
    cfg.log_events = False
    cfg.circuit_breaker = False
    cfg.price_input_per_mtok = 2.0
    cfg.price_output_per_mtok = 8.0
    cfg.price_cached_per_mtok = 0.5
    cfg.price_cache_write_per_mtok = 8.0
    for key in ("price_input_per_mtok", "price_output_per_mtok",
                "price_cached_per_mtok", "price_cache_write_per_mtok"):
        cfg.sources[key] = "profile 'mock' (explicit)"
    return cfg


def _plan(root, cid="camp_usage_1", *, max_cost=2.0):
    return CampaignPlan(
        campaign_id=cid, goal="campaign usage", project_root=str(root),
        is_git=False, use_worktrees=False, approved=True,
        max_cost=max_cost,
        work_packages=[
            WorkPackage(wp_id="WP-1", title="one", status="pending"),
            WorkPackage(wp_id="WP-2", title="two", status="pending",
                        dependencies=["WP-1"]),
        ])


def test_result_usage_evidence_never_defaults_missing_to_confirmed_zero():
    missing = CampaignRunner._result_usage({})
    assert missing["usage_status"] == "missing"
    assert missing["usage_complete"] is False
    assert missing["usage_observed"] is False
    legacy = CampaignRunner._result_usage(
        {"tokens_in": 120, "tokens_out": 45, "cost_usd": 0.0125})
    assert legacy["usage_status"] == "legacy_unverified"
    assert legacy["usage_complete"] is False
    assert legacy["usage_observed"] is True
    complete = CampaignRunner._result_usage({
        "tokens_in": 100, "tokens_out": 20, "cost_usd": 0.003,
        "usage_status": "complete", "usage_complete": True,
        "usage_evidence": "reported"})
    assert complete["usage_complete"] is True
    assert complete["cost_micro_usd"] == 3000


def test_legacy_campaign_fallback_is_explicitly_incomplete(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    plan = _plan(root)
    journal = CampaignJournal(root, plan.campaign_id, plan=plan)

    def executor(wp, ctx):
        return {"ok": True, "summary": "done", "no_change_needed": True,
                "tokens_in": 100, "tokens_out": 20, "cost_usd": 0.0125}

    events = make_journal_event_callback(journal)
    runner = CampaignRunner(
        plan, cfg=_cfg(), wp_executor=executor,
        journal_hook=make_journal_hook(journal),
        event_callback=events)
    summary = runner.run()
    assert summary["applied"] == ["WP-1", "WP-2"]
    # Journal legacy ledger still accumulates for existing consumers.
    assert journal.ledger.tokens_in == 200
    assert journal.ledger.cost_usd == pytest.approx(0.025)

    report = cockpit.campaign_usage_report(root, plan.campaign_id, journal=journal)
    assert report["evidence_source"] == "legacy_journal_incomplete"
    assert report["complete"] is False
    assert report["summary"]["known_cost"]["source"] == \
        "legacy_journal_unverified"
    assert report["summary"]["known_cost"]["settled_attempts"] == 0
    assert report["coverage"]["missing"] == 2
    assert report["rule_counters"]["counters"][
        "cumulative_settled_spend"]["evidence"] == "legacy_unverified"
    assert report["warnings"]

    detail = cockpit.detail_payload(root, plan.campaign_id)
    assert detail["budget"]["usage"]["legacy_incomplete"] is True
    assert detail["campaign"]["usage"]["evidence_source"] == \
        "legacy_journal_incomplete"


def test_durable_campaign_ledger_lineage_unique_rollups_and_handoff(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    plan = _plan(root)
    journal = CampaignJournal(root, plan.campaign_id, plan=plan)
    cfg = _cfg()
    ledger = billing.create_task_ledger(
        plan.campaign_id, workspace_root=root, strict=False)
    session_ctx.bind_usage_ledger(
        cfg, ledger, root_task_id=plan.campaign_id,
        campaign_id=plan.campaign_id, session_id="ses_camp",
        actor="campaign", role="coordinator")
    # Coordinator, worker, grandchild, retry, verification rows.
    rows = [
        ("coord", "", "", "coordinator", 1, "ses_camp"),
        ("WP-1", "", "worker", "worker", 1, "ses_wp1"),
        ("child-1", "WP-1", "worker", "worker", 1, "ses_child1"),
        ("WP-1", "", "worker", "worker", 2, "ses_wp1"),
        ("verify-1", "WP-1", "verifier", "verifier", 1, "ses_verify"),
    ]
    for child, parent, role, actor, attempt, sid in rows:
        q = billing.quote_attempt(
            cfg,
            payload={"model": cfg.model,
                     "messages": [{"role": "user", "content": "hi"}]},
            max_tokens=200, wire_model=cfg.model,
            root_task_id=plan.campaign_id, child_id=child,
            parent_task_id=parent, campaign_id=plan.campaign_id,
            session_id=sid, actor=actor, role=role,
            retry_of=(child if attempt > 1 else ""),
            attempt_index=attempt)
        rid = ledger.reserve(q)
        ledger.mark_dispatched(rid)
        cost = billing.compute_actual_cost(q, {
            "prompt_tokens": 1000, "completion_tokens": 200,
            "cached_tokens": 400, "reasoning_tokens": 80,
            "total_tokens": 1200})
        ledger.settle(rid, cost, seconds=0.1)
    report = cockpit.campaign_usage_report(root, plan.campaign_id, journal=journal)
    assert report["evidence_source"] == "durable-ledger"
    assert len(report["detail"]["attempts"]) == 5
    assert report["coverage"]["complete"] == 5
    assert report["detail"]["own"]["attempts"] == 3
    assert report["detail"]["inclusive"]["attempts"] == 5
    assert report["summary"]["known_cost"]["amount_micro_usd"] == 15000
    # Unique rows only: child rollup does not double-sum into inclusive.
    child = report["detail"]["attempts"][2]
    assert child["child_id"] == "child-1"
    assert child["parent_task_id"] == "WP-1"
    retry = [r for r in report["detail"]["attempts"]
             if r["child_id"] == "WP-1" and r["attempt_index"] == 2][0]
    assert retry["retry_of"] == "WP-1"
    assert report["detail"]["rollups"]["by_role"]["verifier"]["attempts"] == 1

    summary = cockpit.campaign_usage_summary(root, plan.campaign_id, journal=journal)
    assert summary["complete"] is True
    assert summary["unique_attempt_rows"] == 5
    assert summary["own"]["attempts"] == 3
    assert summary["inclusive"]["attempts"] == 5
    report_obj = HandoffReport(
        campaign_id=plan.campaign_id, ledger=journal.ledger.to_dict(),
        usage=summary)
    md = report_obj.to_markdown()
    assert "## Usage evidence" in md
    assert "inclusive_attempts: 5" in md
    assert "legacy fallback" not in md
    journal.save()
    detail = cockpit.detail_payload(root, plan.campaign_id)
    assert detail["budget"]["usage"]["coverage"]["complete"] == 5


def test_campaign_status_exposes_usage_evidence(tmp_path, capsys,
                                                monkeypatch):
    root = tmp_path / "proj"
    root.mkdir()
    monkeypatch.chdir(root)
    code = dispatch.main(["campaign", "plan", "usage goal", "--json"])
    out = capsys.readouterr().out
    assert code == 0
    cid = json.loads(out)["campaign_id"]
    code = dispatch.main(["campaign", "status", cid, "--json"])
    out = capsys.readouterr().out
    assert code == 0
    status = json.loads(out)
    assert status["usage"]["evidence_source"] == "legacy_journal_incomplete"
    assert status["usage"]["legacy_incomplete"] is True
    assert status["verdict"]["state"] == "Implemented"


def test_campaign_usage_cli_resolves_durable_campaign_identity_safely(
        tmp_path, capsys):
    root = tmp_path / "proj"
    root.mkdir()
    cid_a = "camp_f0bde6f8bfdf4260"
    cid_b = "camp_ffffffffffffffff"
    for cid, attempts in ((cid_a, 2), (cid_b, 3)):
        cfg = _cfg()
        ledger = billing.create_task_ledger(
            cid, workspace_root=root, strict=False)
        session_ctx.bind_usage_ledger(
            cfg, ledger, root_task_id=cid, campaign_id=cid,
            session_id=f"ses_{cid}", actor="campaign", role="coordinator")
        for index in range(attempts):
            q = billing.quote_attempt(
                cfg,
                payload={"model": cfg.model,
                         "messages": [{"role": "user", "content": "hi"}]},
                max_tokens=200, wire_model=cfg.model,
                root_task_id=cid, campaign_id=cid,
                session_id=f"ses_{cid}", actor="campaign", role="worker",
                child_id=f"WP-{index + 1}", attempt_index=1)
            rid = ledger.reserve(q)
            ledger.mark_dispatched(rid)
            cost = billing.compute_actual_cost(q, {
                "prompt_tokens": 100, "completion_tokens": 10,
                "total_tokens": 110})
            ledger.settle(rid, cost, seconds=0.1)

    # R08 passed a unique shortened campaign id from the fixture dirname.
    short_id = cid_a[:16]
    assert short_id == "camp_f0bde6f8bfd"
    code = dispatch.main([
        "usage", "--root", str(root), "--scope", "campaign",
        "--campaign", short_id, "--json"])
    out, err = capsys.readouterr()
    assert code == 0, err
    report = json.loads(out)
    rows = report["detail"]["attempts"]
    assert report["identity"]["query"]["campaign_id"] == cid_a
    assert len(rows) == 2
    assert {row["campaign_id"] for row in rows} == {cid_a}

    # Exact ids still resolve; unrelated and ambiguous ids stay unauthorized.
    code = dispatch.main([
        "usage", "--root", str(root), "--scope", "campaign",
        "--campaign", cid_b, "--json"])
    out, err = capsys.readouterr()
    assert code == 0, err
    assert len(json.loads(out)["detail"]["attempts"]) == 3
    for bad in ("camp_other", "camp_"):
        code = dispatch.main([
            "usage", "--root", str(root), "--scope", "campaign",
            "--campaign", bad, "--json"])
        out, err = capsys.readouterr()
        assert code == 2, (bad, out, err)
        assert out == ""
        assert "unauthorized" in err
