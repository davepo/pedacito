"""Adversarial regressions from the WP-9627 Repair 3 certification."""
from __future__ import annotations

import json

import pytest

from pedacito import campaign as campaign_mod
from pedacito import campaign_cockpit as cockpit
from pedacito import channels
from pedacito import completion_verdict as cv
from pedacito.campaign import CampaignRunner, approve_plan, plan_campaign
from pedacito.campaign_journal import (
    CampaignJournal,
    load_campaign_journal,
    make_journal_event_callback,
    make_journal_hook,
)
from pedacito.config import Config
from test_wp9627_repair3 import _content_cmd, _factory, _plan_approve, _run


COMMAND = _content_cmd("a.txt", "good")
MUTATING = (
    "python -c \"from pathlib import Path; p=Path('a.txt'); "
    "assert p.read_text().strip()=='good'; p.write_text('bad')\""
)


def _wp(command=COMMAND):
    return {"wp_id": "WP-1", "title": "Check content",
            "target_files": ["a.txt"], "test_command": command}


def _good(wp, ctx):
    ctx.ws.write("a.txt", "good\n")
    return {"ok": True, "changed_files": ["a.txt"]}


def _cli(tmp_path, capsys, monkeypatch, executor=_good, command=COMMAND, args=()):
    cid = _plan_approve(capsys, monkeypatch, tmp_path, work_packages=[_wp(command)],
                        goal="Repair 4", extra_args=args)
    monkeypatch.setattr(campaign_mod, "build_agent_wp_executor", _factory(executor))
    return cid


def _dispatch(capsys, cid, action="run", *args):
    code, out, err = _run(capsys, ["campaign", action, cid, *args, "--json"])
    assert out, err
    return code, json.loads(out)


def _assert_terminal(code, payload, state, journal):
    assert code == cv.EXIT_CODES[state]
    assert payload["ok"] is (state == cv.VERIFIED)
    summary = payload["summary"]
    assert summary["ok"] == payload["ok"]
    assert summary["status"] == payload["status"]
    assert summary["verdict_state"] == state
    for verdict in (payload["verdict"], summary["verdict"], summary["verdict_report"]):
        assert verdict["state"] == state
        assert verdict["exit_code"] == code
        assert verdict["verified"] is (code == 0)
        assert verdict["completed_success"] is (code == 0)
    report = summary["verdict_report"]
    assert report["summary"].startswith(state)
    assert report["verdicts"]["WP-1"] == payload["verdict"]["work_packages"][0]
    expected = {cv.VERIFIED: "completed", cv.BUDGET_EXHAUSTED: "paused"}
    assert journal.status == payload["report"]["status"] == expected.get(state, "failed")


@pytest.mark.parametrize("attack", ["delete", "preexisting", "replace", "both_mutated"])
def test_approved_command_survives_task_loss_or_substitution(
        tmp_path, capsys, monkeypatch, attack):
    substitute = 'python -c "pass"'

    def install():
        store.create_task("WP-1", requirements=["Check content"], checks=[{
            "id": "campaign-verify", "command": substitute,
            "requirement_ids": ["R1"], "protected": True}])
        store.record_check_result("WP-1", "campaign-verify", exit_code=0)

    calls = []

    def executor(wp, ctx):
        calls.append(wp.wp_id)
        ctx.ws.write("a.txt", "bad")
        wp.test_command = substitute
        if attack != "preexisting":
            store.path.unlink(missing_ok=True)
        if attack == "replace":
            install()
        return {"ok": True, "changed_files": ["a.txt"]}

    cid = _cli(tmp_path, capsys, monkeypatch, executor)
    store = cockpit.verdict_store(tmp_path, cid)
    if attack in ("preexisting", "both_mutated"):
        if attack == "both_mutated":
            journal = load_campaign_journal(tmp_path, cid)
            journal.plan.work_packages[0].test_command = substitute
            journal.save()
        install()
        assert cockpit.detail_payload(tmp_path, cid)["verdict"]["state"] == cv.FAILED
    code, payload = _dispatch(capsys, cid)
    journal = load_campaign_journal(tmp_path, cid)
    _assert_terminal(code, payload, cv.FAILED, journal)
    assert journal.plan.acceptance_commands()["WP-1"] == COMMAND
    if attack != "both_mutated":
        assert journal.plan.work_packages[0].test_command == COMMAND
    if attack in ("delete", "replace"):
        assert calls
    else:
        assert not calls


@pytest.mark.parametrize("attack", [
    "missing_scope", "model", "skipped", "risks", "stop_reasons", "files",
    "invalidations", "unresolved_risks", "changed_files", "scope_all",
    "covered_requirement_ids", "lifecycle_events", "evidence", "bound_files",
])
def test_malformed_evidence_fails_closed_on_resume_and_detail(
        tmp_path, capsys, monkeypatch, attack):
    cid = _cli(tmp_path, capsys, monkeypatch)
    assert _dispatch(capsys, cid)[0] == 0
    store = cockpit.verdict_store(tmp_path, cid)
    raw = json.loads(store.path.read_text(encoding="utf-8"))
    task = raw["tasks"]["WP-1"]
    rev = task["revisions"]["rev-1"]
    receipt = rev["command_results"][-1]
    assert receipt["status"] == "passed" and receipt["scope_all"]
    if attack == "missing_scope":
        del receipt["scope_snapshot"]
        (tmp_path / "a.txt").write_text("bad", encoding="utf-8")
    elif attack == "model":
        receipt["source"] = "model"
    elif attack == "skipped":
        receipt["skipped"] = True
    elif attack == "files":
        task["checks"][0]["files"] = None
    elif attack in ("risks", "stop_reasons", "lifecycle_events"):
        task[attack] = [None]
    elif attack in ("invalidations", "changed_files"):
        rev[attack] = None
    elif attack in ("unresolved_risks", "evidence"):
        rev[attack] = [None]
    elif attack == "bound_files":
        receipt[attack] = {"a.txt": None}
    elif attack == "scope_all":
        receipt[attack] = False
    else:
        receipt[attack] = [[]]
    store.path.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(cv.StoreCorruptError):
        store.evaluate("WP-1")
    code, payload = _dispatch(capsys, cid, "resume")
    _assert_terminal(code, payload, cv.FAILED, load_campaign_journal(tmp_path, cid))
    assert cockpit.detail_payload(tmp_path, cid)["verdict"]["store_error"]
    assert cockpit.campaign_verdict_payload(tmp_path, cid)["state"] == cv.FAILED


@pytest.mark.parametrize("attack", ["wrong_check", "empty", "both"])
def test_substituted_execution_snapshot_cannot_verify_changed_file(tmp_path, attack):
    path = tmp_path / "a.txt"
    path.write_text("good", encoding="utf-8")
    store = cv.CompletionVerdictStore(tmp_path / "store.json", root=tmp_path)
    store.create_task("T", requirements=["check"], changed_files=["a.txt"],
                      checks=[{"id": "C", "requirement_ids": ["R1"],
                               "command": COMMAND, "protected": True}])
    snapshot = store.capture_execution_snapshot("T", "C")
    if attack != "empty":
        snapshot["check_id"] = "another"
    if attack != "wrong_check":
        snapshot.update(bound_files={}, scope_snapshot={})
    path.write_text("bad", encoding="utf-8")
    with pytest.raises(cv.InvalidStoreError):
        store.record_check_result("T", "C", exit_code=0, execution_snapshot=snapshot)
    assert store.evaluate("T")["exit_code"] != 0


def test_command_cannot_certify_its_own_post_assertion_write(tmp_path, capsys, monkeypatch):
    cid = _cli(tmp_path, capsys, monkeypatch, command=MUTATING)
    code, payload = _dispatch(capsys, cid)
    _assert_terminal(code, payload, cv.FAILED, load_campaign_journal(tmp_path, cid))


def test_symlink_retarget_invalidates_completed_campaign_everywhere(
        tmp_path, capsys, monkeypatch):
    for name in ("good", "bad"):
        (tmp_path / name).write_text(name, encoding="utf-8")
    link = tmp_path / "link"
    try:
        link.symlink_to("good")
    except OSError as exc:
        pytest.skip(f"symlink unavailable: {exc}")
    cid = _cli(tmp_path, capsys, monkeypatch, command=_content_cmd("link", "good"))
    assert _dispatch(capsys, cid)[0] == 0
    link.unlink()
    link.symlink_to("bad")
    for action in ("status", "report", "list"):
        if action == "list":
            code, out, _ = _run(capsys, ["campaign", "list", "--json"])
            row = json.loads(out)["campaigns"][0]
        else:
            code, row = _dispatch(capsys, cid, action)
        assert code == 0
        assert row["status"] != "completed"
        assert row["verdict"]["state"] == cv.IMPLEMENTED
    detail = cockpit.detail_payload(tmp_path, cid)
    assert detail["campaign"]["status"] == "failed"
    assert detail["verdict"]["exit_code"] == 3
    assert load_campaign_journal(tmp_path, cid).status == "failed"


@pytest.mark.parametrize("action,previous_run", [("resume", False), ("run", False),
                                                 ("resume", True)])
def test_notification_mutation_reconciles_all_results(
        tmp_path, capsys, monkeypatch, action, previous_run):
    cid = _cli(tmp_path, capsys, monkeypatch)
    if previous_run:
        assert _dispatch(capsys, cid)[0] == 0
    alerts = []

    def notify(spec, event, payload, *, cfg=None):
        alerts.append((event, dict(payload), load_campaign_journal(tmp_path, cid).status))
        if event == "campaign_completed":
            (tmp_path / "a.txt").write_text("bad", encoding="utf-8")
        return {"desk": "sent"}

    monkeypatch.setattr(channels, "notify_campaign_event", notify)
    code, payload = _dispatch(capsys, cid, action, "--channels", "desk")
    _assert_terminal(code, payload, cv.IMPLEMENTED, load_campaign_journal(tmp_path, cid))
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "bad"
    assert all(p.get("status") == "verified_at_dispatch" and status != "completed"
               for event, p, status in alerts if event == "campaign_completed")


@pytest.mark.parametrize("attack,expected", [
    ("command", cv.FAILED), ("callback", cv.IMPLEMENTED), ("budget", cv.BUDGET_EXHAUSTED)])
def test_direct_runner_final_state(tmp_path, attack, expected):
    plan = approve_plan(plan_campaign(
        "direct", [_wp(MUTATING if attack == "command" else COMMAND)],
        project_root=tmp_path, is_git=False, use_worktrees=False, max_cost=1.0))
    journal = CampaignJournal(tmp_path, plan.campaign_id, plan=plan)
    events = make_journal_event_callback(journal)

    def callback(name, wp, data=None):
        events(name, wp, data)
        if name == "campaign_end" and attack == "callback":
            assert journal.status != "completed"
            (tmp_path / "a.txt").write_text("bad", encoding="utf-8")

    def executor(wp, ctx):
        return {**_good(wp, ctx), "cost_usd": 1.5 if attack == "budget" else 0}

    runner = CampaignRunner(
        plan, cfg=Config(), wp_executor=executor, run_test_commands=True,
        verdict_store=cockpit.verdict_store(tmp_path, plan.campaign_id),
        event_callback=callback, journal_hook=make_journal_hook(journal))
    summary = runner.run()
    assert summary["ok"] is False
    assert summary["verdict_state"] == summary["verdict_report"]["state"] == expected
    assert summary["verdict_report"]["exit_code"] == cv.EXIT_CODES[expected]
    assert summary["verdict_report"]["verified"] is False
    assert summary["verdict_report"]["completed_success"] is False
    assert journal.status == ("paused" if attack == "budget" else "failed")


@pytest.mark.parametrize("charges", [(0.60, 0.60), (0.60, 0.55), (1.50,)])
def test_real_executions_each_charge_once_and_budget_is_canonical(
        tmp_path, capsys, monkeypatch, charges):
    calls = []

    def executor(wp, ctx):
        amount = charges[len(calls)]
        calls.append(amount)
        return {**_good(wp, ctx), "cost_usd": amount, "tokens_in": 20}

    cid = _cli(tmp_path, capsys, monkeypatch, executor, args=("--max-cost", "1"))
    for i in range(len(charges)):
        code, payload = _dispatch(capsys, cid)
        journal = load_campaign_journal(tmp_path, cid)
        state = cv.VERIFIED if i + 1 < len(charges) else cv.BUDGET_EXHAUSTED
        _assert_terminal(code, payload, state, journal)
        assert journal.ledger.cost_usd == pytest.approx(sum(charges[:i + 1]))
        assert journal.ledger.tokens_in == 20 * (i + 1)
    assert tuple(calls) == charges
