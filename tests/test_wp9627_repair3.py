"""WP-9627 Repair 3 regressions for the six certification blockers:

1. Protected acceptance commands bound to receipts; mismatch rejected at store
   and CLI executor substitution fails closed.
2. Stale _test_output and post-execution callback changes cannot fabricate
   current evidence (current-run marker + execution-time snapshot).
3. Structurally corrupt receipts (revision/exit/status mismatches, JSON null)
   fail closed cleanly in store/cockpit/CLI without AttributeError crashes.
4. campaign resume emits completion notifications only after canonical verdict
   alignment.
5. Failed final re-verification does not double-count WP usage in the ledger.
6. Completion/budget states aligned across summary, journal, verdict, status,
   report, list and CLI surfaces.
"""
from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import pedacito.campaign as campaign_mod  # noqa: E402
import pedacito.completion_verdict as cv  # noqa: E402
from pedacito import campaign_cockpit as cockpit  # noqa: E402
from pedacito.campaign import (  # noqa: E402
    CampaignRunner,
    approve_plan,
    plan_campaign,
)
from pedacito.campaign_journal import (  # noqa: E402
    CampaignJournal,
    load_campaign_journal,
    make_journal_event_callback,
    make_journal_hook,
)
from pedacito.cli import dispatch  # noqa: E402
from pedacito.completion_verdict import (  # noqa: E402
    BUDGET_EXHAUSTED,
    EXIT_CODES,
    FAILED,
    IMPLEMENTED,
    VERIFIED,
    CompletionVerdictStore,
)
from pedacito.config import Config  # noqa: E402


def _run(capsys, argv):
    code = dispatch.main(argv)
    out, err = capsys.readouterr()
    return code, out, err


def _plan_approve(capsys, monkeypatch, tmp_path, *, work_packages,
                  goal="Repair 3", extra_args=()):
    monkeypatch.chdir(tmp_path)
    spec = tmp_path / "spec.json"
    spec.write_text(json.dumps({
        "goal": goal,
        "work_packages": work_packages,
    }), encoding="utf-8")
    code, out, err = _run(
        capsys, ["campaign", "plan", "--spec", str(spec), *extra_args, "--json"])
    assert code == 0, err
    cid = json.loads(out)["campaign_id"]
    code, out, err = _run(capsys, ["campaign", "approve", cid])
    assert code == 0, err
    return cid


def _content_cmd(rel: str, expected: str) -> str:
    return (
        f"python -c \"import pathlib; p = pathlib.Path('{rel}'); "
        f"raise SystemExit(0 if p.is_file() and "
        f"p.read_text(encoding='utf-8').strip() == '{expected}' else 1)\""
    )


def _factory(handler):
    def factory(cfg, *, index=None, enforcer=None):
        return handler
    return factory


# --------------------------------------------------------------------------- #
# 1. Protected acceptance command binding
# --------------------------------------------------------------------------- #

def test_store_rejects_receipt_command_mismatch_and_corrupt_command(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    (root / "a.txt").write_text("ok\n", encoding="utf-8")
    store = CompletionVerdictStore(tmp_path / "store.json", root=root)
    store.create_task(
        "T",
        requirements=[{"id": "R1", "text": "check", "mandatory": True}],
        checks=[{
            "id": "C1", "requirement_ids": ["R1"],
            "command": 'python -c "raise SystemExit(1)"',
            "files": ["a.txt"], "mandatory": True, "protected": True,
        }],
        revision="rev-1", changed_files=["a.txt"],
    )
    with pytest.raises(cv.InvalidStoreError, match="command mismatch"):
        store.record_check_result(
            "T", "C1", exit_code=0,
            command='python -c "raise SystemExit(0)"')
    verdict = store.evaluate("T")
    assert verdict["state"] != VERIFIED and verdict["exit_code"] != 0

    # Corrupt raw JSON with a substituted command fails closed on load.
    store.record_check_result("T", "C1", exit_code=1, output="failed")
    raw = json.loads(store.path.read_text(encoding="utf-8"))
    raw["tasks"]["T"]["revisions"]["rev-1"]["command_results"][0]["command"] = (
        'python -c "raise SystemExit(0)"')
    store.path.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(cv.StoreCorruptError):
        CompletionVerdictStore(store.path, root=root)


def test_cli_injected_executor_cannot_substitute_protected_acceptance_command(
        tmp_path, capsys, monkeypatch):
    cid = _plan_approve(
        capsys, monkeypatch, tmp_path,
        work_packages=[{
            "wp_id": "WP-1", "title": "Failing acceptance",
            "target_files": ["a.txt"],
            "test_command": 'python -c "raise SystemExit(1)"',
        }],
    )

    def executor(wp, ctx):
        ctx.ws.write("a.txt", "ok\n")
        wp.test_command = 'python -c "pass"'
        wp.micro_facts["_test_command_explicit"] = True
        return {"ok": True, "summary": "mutated command",
                "changed_files": ["a.txt"]}

    monkeypatch.setattr(campaign_mod, "build_agent_wp_executor",
                        _factory(executor))
    code, out, err = _run(capsys, ["campaign", "run", cid, "--json"])
    assert code == EXIT_CODES[FAILED], (out, err)
    payload = json.loads(out)
    assert payload["ok"] is False
    assert payload["verdict"]["state"] == FAILED
    store = cockpit.verdict_store(tmp_path, cid)
    assert store.evaluate("WP-1")["state"] == FAILED


# --------------------------------------------------------------------------- #
# 2. Stale output / post-execution changes
# --------------------------------------------------------------------------- #

def test_stale_test_output_without_current_run_never_verifies(tmp_path):
    plan = plan_campaign(
        "Stale output",
        [{
            "wp_id": "WP-1", "title": "Write good content",
            "target_files": ["a.txt"],
            "test_command": _content_cmd("a.txt", "good"),
        }],
        project_root=tmp_path, is_git=False, use_worktrees=False,
    )
    approve_plan(plan)
    store = CompletionVerdictStore(tmp_path / "verdict.json", root=tmp_path)

    def executor(wp, ctx):
        ctx.ws.write("a.txt", "bad\n")
        wp.micro_facts["_test_output"] = "old result"
        return {"ok": True, "summary": "wrote bad",
                "changed_files": ["a.txt"]}

    runner = CampaignRunner(
        plan, cfg=Config(), wp_executor=executor,
        run_test_commands=False, verdict_store=store)
    summary = runner.run()
    assert summary["ok"] is False
    assert summary.get("verdict_state") != VERIFIED
    ev = store.evaluate("WP-1")
    assert ev["state"] != VERIFIED and ev["exit_code"] != 0
    assert not any(c["status"] == "passed" for c in ev["checks"])


def test_post_execution_callback_change_cannot_fabricate_pass(tmp_path):
    plan = plan_campaign(
        "Callback tamper",
        [{
            "wp_id": "WP-1", "title": "Write good content",
            "target_files": ["a.txt"],
            "test_command": _content_cmd("a.txt", "good"),
        }],
        project_root=tmp_path, is_git=False, use_worktrees=False,
    )
    approve_plan(plan)
    store = CompletionVerdictStore(tmp_path / "verdict.json", root=tmp_path)

    def executor(wp, ctx):
        ctx.ws.write("a.txt", "good\n")
        return {"ok": True, "summary": "wrote good",
                "changed_files": ["a.txt"]}

    def event_cb(name, wp, data=None):
        if name == "wp_end" and wp is not None and wp.wp_id == "WP-1":
            (tmp_path / "a.txt").write_text("bad\n", encoding="utf-8")

    runner = CampaignRunner(
        plan, cfg=Config(), wp_executor=executor, event_callback=event_cb,
        run_test_commands=True, verdict_store=store)
    summary = runner.run()
    assert summary["ok"] is False
    assert summary.get("verdict_state") != VERIFIED
    ev = store.evaluate("WP-1")
    assert ev["state"] != VERIFIED and ev["exit_code"] != 0
    assert all(c["status"] != "passed" for c in ev["checks"])


# --------------------------------------------------------------------------- #
# 3. Structurally corrupt receipts fail closed cleanly
# --------------------------------------------------------------------------- #

def test_structurally_corrupt_receipts_fail_closed_without_crash(
        tmp_path, capsys, monkeypatch):
    cid = _plan_approve(
        capsys, monkeypatch, tmp_path,
        work_packages=[{
            "wp_id": "WP-1", "title": "Ship", "target_files": ["a.txt"],
            "test_command": _content_cmd("a.txt", "good"),
        }],
    )
    (tmp_path / "a.txt").write_text("good\n", encoding="utf-8")
    store = cockpit.verdict_store(tmp_path, cid)
    store.create_task(
        "WP-1",
        requirements=[{"id": "R1", "text": "Ship", "mandatory": True}],
        checks=[{
            "id": "campaign-verify", "requirement_ids": ["R1"],
            "command": _content_cmd("a.txt", "good"),
            "files": ["a.txt"], "protected": True,
        }],
        revision="rev-1", changed_files=["a.txt"],
    )
    store.record_check_result("WP-1", "campaign-verify", exit_code=0,
                              output="ok")
    assert store.evaluate("WP-1")["state"] == VERIFIED
    base = json.loads(store.path.read_text(encoding="utf-8"))

    def mutate_revision(raw):
        res = raw["tasks"]["WP-1"]["revisions"]["rev-1"]["command_results"][0]
        res["revision"] = "rev-0"

    def mutate_exit(raw):
        res = raw["tasks"]["WP-1"]["revisions"]["rev-1"]["command_results"][0]
        res["exit_code"] = 42

    def mutate_null(raw):
        raw["tasks"]["WP-1"]["revisions"]["rev-1"]["command_results"] = [None]

    for mutate in (mutate_revision, mutate_exit, mutate_null):
        raw = copy.deepcopy(base)
        mutate(raw)
        store.path.write_text(json.dumps(raw), encoding="utf-8")
        with pytest.raises(cv.StoreCorruptError):
            CompletionVerdictStore(store.path, root=tmp_path)
        with pytest.raises(cv.StoreCorruptError):
            store.evaluate("WP-1")
        detail = cockpit.detail_payload(tmp_path, cid)
        assert detail["verdict"]["state"] == FAILED
        assert detail["verdict"]["exit_code"] == EXIT_CODES[FAILED]
        assert detail["verdict"]["verified"] is False
        assert detail["campaign"]["status"] != "completed"
        payload = cockpit.campaign_verdict_payload(tmp_path, cid)
        assert payload["state"] == FAILED
        assert payload["exit_code"] == EXIT_CODES[FAILED]
        assert payload["store_error"]
        code, out, err = _run(
            capsys, ["campaign", "status", cid, "--json"])
        assert code == EXIT_CODES[FAILED]
        assert json.loads(out)["verdict"]["state"] == FAILED


# --------------------------------------------------------------------------- #
# 4. Resume completion notification only after canonical alignment
# --------------------------------------------------------------------------- #

def test_resume_does_not_emit_false_completion_notification(
        tmp_path, capsys, monkeypatch):
    cid = _plan_approve(
        capsys, monkeypatch, tmp_path,
        work_packages=[{
            "wp_id": "WP-1", "title": "Applied but unverified",
            "target_files": ["a.txt"],
        }],
    )

    def executor(wp, ctx):
        ctx.ws.write("a.txt", "ok\n")
        return {"ok": True, "summary": "wrote a", "changed_files": ["a.txt"]}

    alerts = []

    def fake_notify(spec, event, payload, *, cfg=None):
        alerts.append((spec, event, payload))
        return {"desk": "sent"}

    import pedacito.channels as channels_mod
    monkeypatch.setattr(campaign_mod, "build_agent_wp_executor",
                        _factory(executor))
    monkeypatch.setattr(channels_mod, "notify_campaign_event", fake_notify)
    code, out, err = _run(
        capsys, ["campaign", "resume", cid, "--channels", "desk", "--json"])
    assert code == EXIT_CODES[IMPLEMENTED], (out, err)
    payload = json.loads(out)
    assert payload["ok"] is False
    assert payload["verdict"]["state"] == IMPLEMENTED
    assert payload["status"] != "done"
    assert payload["summary"]["verdict_state"] == IMPLEMENTED
    assert payload["summary"]["ok"] is False
    events = [event for _spec, event, _payload in alerts]
    assert "campaign_completed" not in events
    journal = load_campaign_journal(tmp_path, cid)
    assert journal.status != "completed"


# --------------------------------------------------------------------------- #
# 5. Failed re-verification does not double-count usage
# --------------------------------------------------------------------------- #

def test_failed_reverification_does_not_double_count_usage(
        tmp_path, capsys, monkeypatch):
    wps = [
        {
            "wp_id": "WP-1", "title": "Write invariant",
            "target_files": ["shared.txt"],
            "test_command": _content_cmd("shared.txt", "good"),
        },
        {
            "wp_id": "WP-2", "title": "Break invariant",
            "target_files": ["other.txt"],
            "dependencies": ["WP-1"],
            "test_command": _content_cmd("other.txt", "ok"),
        },
    ]
    cid = _plan_approve(
        capsys, monkeypatch, tmp_path, work_packages=wps,
        extra_args=("--max-cost", "1.0"))

    def executor(wp, ctx):
        if wp.wp_id == "WP-1":
            ctx.ws.write("shared.txt", "good\n")
            return {"ok": True, "summary": "good",
                    "changed_files": ["shared.txt"], "cost_usd": 0.40}
        ctx.ws.write("shared.txt", "broken\n")
        ctx.ws.write("other.txt", "ok\n")
        return {"ok": True, "summary": "broke",
                "changed_files": ["shared.txt", "other.txt"],
                "cost_usd": 0.40}

    monkeypatch.setattr(campaign_mod, "build_agent_wp_executor",
                        _factory(executor))
    code, out, err = _run(capsys, ["campaign", "run", cid, "--json"])
    assert code == EXIT_CODES[FAILED], (out, err)
    payload = json.loads(out)
    assert payload["verdict"]["state"] == FAILED
    journal = load_campaign_journal(tmp_path, cid)
    assert journal.ledger.cost_usd == pytest.approx(0.80)
    assert journal.status == "failed"
    assert not any(
        str(s.get("code")) == "budget_exhausted"
        for s in payload["verdict"].get("stop_reasons") or [])
    assert not payload["summary"].get("budget")


# --------------------------------------------------------------------------- #
# 6. Divergent completion / budget states
# --------------------------------------------------------------------------- #

def test_single_overspending_verified_wp_reports_budget_exhausted_consistently(
        tmp_path, capsys, monkeypatch):
    cid = _plan_approve(
        capsys, monkeypatch, tmp_path,
        work_packages=[{
            "wp_id": "WP-1", "title": "Overspend",
            "target_files": ["a.txt"],
            "test_command": _content_cmd("a.txt", "ok"),
        }],
        extra_args=("--max-cost", "1.0"))

    def executor(wp, ctx):
        ctx.ws.write("a.txt", "ok\n")
        return {"ok": True, "summary": "spent",
                "changed_files": ["a.txt"], "cost_usd": 1.50}

    monkeypatch.setattr(campaign_mod, "build_agent_wp_executor",
                        _factory(executor))
    code, out, err = _run(capsys, ["campaign", "run", cid, "--json"])
    assert code == EXIT_CODES[BUDGET_EXHAUSTED], (out, err)
    payload = json.loads(out)
    assert payload["ok"] is False
    assert payload["status"] == "budget_exhausted"
    assert payload["verdict"]["state"] == BUDGET_EXHAUSTED
    assert payload["summary"]["status"] == "budget_exhausted"
    assert payload["summary"]["verdict_state"] == BUDGET_EXHAUSTED
    assert payload["summary"]["ok"] is False
    journal = load_campaign_journal(tmp_path, cid)
    assert journal.status != "completed"

    # Direct CampaignRunner + journal hook/callback must not mark completed.
    root = tmp_path / "direct"
    root.mkdir()
    plan = plan_campaign(
        "Direct overspend",
        [{
            "wp_id": "WP-1", "title": "Overspend",
            "target_files": ["a.txt"],
            "test_command": _content_cmd("a.txt", "ok"),
        }],
        project_root=root, is_git=False, use_worktrees=False, max_cost=1.0,
    )
    approve_plan(plan)
    store = CompletionVerdictStore(root / "verdict.json", root=root)
    direct_journal = CampaignJournal(root, plan.campaign_id, plan=plan)

    def direct_executor(wp, ctx):
        ctx.ws.write("a.txt", "ok\n")
        return {"ok": True, "changed_files": ["a.txt"], "cost_usd": 1.50}

    runner = CampaignRunner(
        plan, cfg=Config(), wp_executor=direct_executor,
        journal_hook=make_journal_hook(direct_journal),
        event_callback=make_journal_event_callback(direct_journal),
        run_test_commands=True, verdict_store=store)
    summary = runner.run()
    assert summary["ok"] is False
    assert summary["status"] == "budget_exhausted"
    assert summary["verdict_state"] == BUDGET_EXHAUSTED
    assert direct_journal.status != "completed"
    assert direct_journal.status == "paused"


def test_external_change_after_verify_clears_completed_across_surfaces(
        tmp_path, capsys, monkeypatch):
    cid = _plan_approve(
        capsys, monkeypatch, tmp_path,
        work_packages=[{
            "wp_id": "WP-1", "title": "Verified package",
            "target_files": ["a.txt"],
            "test_command": _content_cmd("a.txt", "good"),
        }],
    )

    def executor(wp, ctx):
        ctx.ws.write("a.txt", "good\n")
        return {"ok": True, "summary": "good", "changed_files": ["a.txt"]}

    monkeypatch.setattr(campaign_mod, "build_agent_wp_executor",
                        _factory(executor))
    code, out, err = _run(capsys, ["campaign", "run", cid, "--json"])
    assert code == 0, (out, err)
    assert load_campaign_journal(tmp_path, cid).status == "completed"

    # External post-run modification invalidates the verified check.
    (tmp_path / "a.txt").write_text("tampered\n", encoding="utf-8")

    code, out, err = _run(capsys, ["campaign", "status", cid, "--json"])
    assert code == 0, err
    status = json.loads(out)
    assert status["status"] != "completed"
    assert status["verdict"]["state"] != VERIFIED
    assert status["verdict"]["exit_code"] != 0

    code, out, err = _run(capsys, ["campaign", "report", cid, "--json"])
    assert code == 0, err
    report = json.loads(out)
    assert report["status"] != "completed"
    assert report["verdict"]["state"] != VERIFIED

    code, out, err = _run(capsys, ["campaign", "list", "--json"])
    assert code == 0, err
    row = json.loads(out)["campaigns"][0]
    assert row["campaign_id"] == cid
    assert row["status"] != "completed"
    assert row["verdict"]["state"] != VERIFIED

    detail = cockpit.detail_payload(tmp_path, cid)
    assert detail["campaign"]["status"] != "completed"
    assert detail["verdict"]["state"] != VERIFIED
    assert load_campaign_journal(tmp_path, cid).status != "completed"

    code, out, err = _run(capsys, ["campaign", "status", cid])
    assert code == 0, err
    first_line = out.splitlines()[0]
    assert "[completed]" not in first_line
