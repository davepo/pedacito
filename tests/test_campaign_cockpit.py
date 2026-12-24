"""WP-8404: the live campaign cockpit, its operator actions, the TUI
`/campaign` command and the static assets.

Every test runs offline and deterministically: the GUI server is the shared
`gui` fixture, the lease manager is a hosted (non-GPU) lease, and checkpoints
live in a temporary project.
"""
# ruff: noqa: F811  (the `gui` fixture is re-exported from test_gui)
from __future__ import annotations

import io
import json
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import campaign_cockpit as cockpit  # noqa: E402
from pedacito import checkpoints, leases  # noqa: E402
from pedacito.campaign_journal import CampaignJournal, load_campaign_journal  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.gui import core  # noqa: E402
from pedacito.tui import TuiSession  # noqa: E402
from test_gui import gui  # noqa: F401,E402  (the shared server fixture)

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "pedacito" / "gui" / "static"
HOSTED = "https://api.example.com/v1"
WPS = [
    {"wp_id": "WP-1", "title": "Core retries", "target_files": ["pedacito/x.py"]},
    {"wp_id": "WP-2", "title": "Docs", "dependencies": ["WP-1"],
     "target_files": ["docs/x.md"]},
]


def _project(tmp_path: Path, monkeypatch) -> Path:
    root = tmp_path / "proj"
    root.mkdir()
    monkeypatch.setattr(core.STATE, "root", root)
    return root


def _seed(root: Path, wps=None, **plan_kwargs) -> str:
    out = cockpit.plan_campaign_action(
        root, "add retries", wps or WPS, max_cost=2.0, max_minutes=30,
        **plan_kwargs)
    return out["campaign_id"]


def _edit_wp(root: Path, cid: str, wp_id: str, **fields) -> CampaignJournal:
    journal = load_campaign_journal(root, cid)
    wp = next(w for w in journal.plan.work_packages if w.wp_id == wp_id)
    for key, value in fields.items():
        setattr(wp, key, value)
    journal.record_wp(wp)
    journal.save()
    return journal


def _journal_json(root: Path, cid: str) -> dict:
    return json.loads((root / ".pedacito" / "campaigns" / f"{cid}.json")
                      .read_text(encoding="utf-8"))


# --------------------------------------------------------------- GUI routes --

def test_campaign_routes_refuse_without_an_open_project(gui, monkeypatch):
    monkeypatch.setattr(core.STATE, "root", None)
    status, data = gui.get("/api/campaign/list")
    assert status == 400 and data["ok"] is False
    status, data = gui.get("/api/campaign/detail?id=camp_x")
    assert status == 400 and data["ok"] is False
    status, data = gui.post("/api/campaign/plan", {"goal": "x"})
    assert status == 400 and data["ok"] is False


def test_list_and_plan_create_an_unapproved_campaign(gui, tmp_path, monkeypatch):
    root = _project(tmp_path, monkeypatch)
    status, data = gui.get("/api/campaign/list")
    assert status == 200 and data["campaigns"] == []

    status, plan = gui.post("/api/campaign/plan", {
        "goal": "ship the cockpit", "max_cost": 1.5, "max_minutes": 20})
    assert status == 200 and plan["ok"] is True
    cid = plan["campaign_id"]
    assert plan["approved"] is False and plan["order"] == ["WP-1"]
    assert (root / ".pedacito" / "campaigns" / f"{cid}.json").is_file()

    status, data = gui.get("/api/campaign/list")
    row = data["campaigns"][0]
    assert row["campaign_id"] == cid and row["goal"] == "ship the cockpit"
    assert row["wp_counts"] == {"pending": 1}

    status, bad = gui.post("/api/campaign/plan", {"goal": "   "})
    assert status == 400 and "goal" in bad["detail"]
    status, bad = gui.post("/api/campaign/plan", {
        "goal": "x", "work_packages": "not-a-list"})
    assert status == 400


def test_detail_reports_dag_leases_burn_and_panel_links(gui, tmp_path, monkeypatch):
    root = _project(tmp_path, monkeypatch)
    cid = _seed(root)
    _edit_wp(root, cid, "WP-1", status="running", profile_tier="worker_fast",
             session_branch_id="wp-WP-1-branch", checkpoint_id="cp_green")
    journal = load_campaign_journal(root, cid)
    journal.ledger.cost_usd = 0.5
    journal.ledger.tokens_in = 1200
    journal.ledger.tokens_out = 340
    journal.ledger.elapsed_seconds = 90.0
    journal.save()

    mgr = leases.default_lease_manager()
    lease = mgr.acquire("wp-WP-1-branch", HOSTED, "hosted-model")
    try:
        status, data = gui.get(f"/api/campaign/detail?id={cid}")
    finally:
        lease.release()
    assert status == 200 and data["ok"] is True
    camp = data["campaign"]
    assert camp["campaign_id"] == cid and camp["approved"] is False
    assert camp["status"] == "pending"

    by_id = {row["wp_id"]: row for row in data["work_packages"]}
    assert list(by_id) == ["WP-1", "WP-2"]           # dependency order
    wp1 = by_id["WP-1"]
    assert wp1["status"] == "running" and wp1["profile_tier"] == "worker_fast"
    assert wp1["session_branch_id"] == "wp-WP-1-branch"
    assert wp1["checkpoint_id"] == "cp_green"
    assert [l["model_id"] for l in wp1["leases"]] == ["hosted-model"]
    assert by_id["WP-2"]["dependencies"] == ["WP-1"]
    assert by_id["WP-2"]["leases"] == []
    assert wp1["links"]["checkpoint_id"] == "cp_green"
    assert wp1["links"]["session_branch_id"] == "wp-WP-1-branch"
    assert wp1["links"]["trace"] == {"campaign_id": cid, "wp_id": "WP-1"}
    assert wp1["links"]["review"] == "WP-1"
    assert wp1["links"]["blackboard"] == str(root.resolve())

    budget = data["budget"]
    assert budget["cost_usd"] == pytest.approx(0.5)
    assert budget["max_cost"] == pytest.approx(2.0)
    assert budget["cost_pct"] == pytest.approx(25.0)
    assert budget["elapsed_seconds"] == pytest.approx(90.0)
    assert budget["max_minutes"] == pytest.approx(30.0)
    assert budget["elapsed_pct"] == pytest.approx(5.0)
    assert budget["tokens_in"] == 1200 and budget["tokens_out"] == 340
    assert budget["exceeded"] is False

    assert data["panels"]["checkpoints"]["campaign_id"] == cid
    assert data["panels"]["trace"]["campaign_id"] == cid
    assert data["panels"]["blackboard"]["scope"] == str(root.resolve())
    assert data["panels"]["session_tree"]["campaign_id"] == cid
    assert data["leases"]["active"] == []            # the lease is attributed to WP-1


def test_detail_rejects_unsafe_and_unknown_ids(gui, tmp_path, monkeypatch):
    _project(tmp_path, monkeypatch)
    status, data = gui.get("/api/campaign/detail?id=../etc")
    assert status == 400 and data["ok"] is False
    status, data = gui.get("/api/campaign/detail?id=camp_missing")
    assert status == 404 and data["ok"] is False
    status, data = gui.get("/api/campaign/detail")
    assert status == 400


def test_approve_pause_and_resume_persist_the_state(gui, tmp_path, monkeypatch):
    import pedacito.campaign as campaign_mod
    root = _project(tmp_path, monkeypatch)
    cid = _seed(root)
    status, data = gui.post("/api/campaign/approve", {"campaign_id": cid})
    assert status == 200 and data["approved"] is True
    assert load_campaign_journal(root, cid).plan.approved is True

    status, data = gui.post("/api/campaign/pause", {"campaign_id": cid})
    assert status == 200 and data["status"] == "paused"
    assert _journal_json(root, cid)["status"] == "paused"

    _edit_wp(root, cid, "WP-1", status="running", checkpoint_id="cp_green")
    monkeypatch.setattr(campaign_mod, "build_agent_wp_executor",
                        _fake_executor_factory())
    status, data = gui.post("/api/campaign/resume", {"campaign_id": cid})
    assert status == 200 and data["status"] == "running"
    assert data["started"] is True and data["async"] is True and data["job_id"]
    assert data["recovered"]["resumed"] == ["WP-1"]
    job = core.STATE.job
    assert job is not None and job.thread is not None
    job.thread.join(timeout=5)
    assert not job.thread.is_alive()
    saved = _journal_json(root, cid)
    # WP-9627 Repair 1: the fake executor provides no authoritative check
    # evidence, so the campaign must not claim completed/Verified.
    assert saved["status"] == "failed"
    assert saved["ledger"]["resume_reason"] == "resumed by operator"
    detail = cockpit.detail_payload(root, cid)
    assert detail["verdict"]["state"] == "Implemented"

    status, data = gui.post("/api/campaign/pause", {"campaign_id": "camp_none"})
    assert status == 404


def test_resume_keeps_the_pause_when_the_budget_is_still_spent(gui, tmp_path, monkeypatch):
    root = _project(tmp_path, monkeypatch)
    cid = _seed(root)
    journal = load_campaign_journal(root, cid)
    journal.ledger.cost_usd = 3.0          # above max_cost 2.0
    journal.save()
    status, data = gui.post("/api/campaign/resume", {"campaign_id": cid})
    assert status == 200
    assert data["budget_exceeded"] is True and data["status"] == "paused"
    assert "max_cost" in data["budget_reason"]


def test_completed_campaigns_refuse_pause_and_takeover(gui, tmp_path, monkeypatch):
    root = _project(tmp_path, monkeypatch)
    cid = _seed(root)
    journal = load_campaign_journal(root, cid)
    journal.status = "completed"
    journal.save()
    status, data = gui.post("/api/campaign/pause", {"campaign_id": cid})
    assert status == 409 and "completed" in data["detail"]
    status, data = gui.post("/api/campaign/takeover", {
        "campaign_id": cid, "wp_id": "WP-1"})
    assert status == 409


def test_steer_and_reassign_are_saved_and_checked(gui, tmp_path, monkeypatch):
    root = _project(tmp_path, monkeypatch)
    cid = _seed(root)
    status, data = gui.post("/api/campaign/steer", {
        "campaign_id": cid, "wp_id": "WP-1", "note": "keep the public API stable"})
    assert status == 200 and data["wp_id"] == "WP-1"
    saved = _journal_json(root, cid)
    assert saved["plan"]["work_packages"][0]["micro_facts"]["operator_steer"] \
        == "keep the public API stable"
    assert saved["wp_records"]["WP-1"]["steer_note"] == "keep the public API stable"

    status, data = gui.post("/api/campaign/steer", {
        "campaign_id": cid, "wp_id": "WP-1", "note": "   "})
    assert status == 400
    status, data = gui.post("/api/campaign/steer", {
        "campaign_id": cid, "wp_id": "WP-9", "note": "x"})
    assert status == 404

    status, data = gui.post("/api/campaign/reassign", {
        "campaign_id": cid, "wp_id": "WP-2", "profile": "worker_strong"})
    assert status == 200 and data["profile_tier"] == "worker_strong"
    assert _journal_json(root, cid)["plan"]["work_packages"][1]["profile_tier"] \
        == "worker_strong"
    status, data = gui.post("/api/campaign/reassign", {
        "campaign_id": cid, "wp_id": "WP-2", "profile": "bad name!"})
    assert status == 400

    _edit_wp(root, cid, "WP-2", status="running")
    status, data = gui.post("/api/campaign/reassign", {
        "campaign_id": cid, "wp_id": "WP-2", "profile": "worker_fast"})
    assert status == 409


def test_gate_approve_and_reject_update_the_journal(gui, tmp_path, monkeypatch):
    root = _project(tmp_path, monkeypatch)
    cid = _seed(root)
    _edit_wp(root, cid, "WP-1", status="gated")
    status, data = gui.post("/api/campaign/gate", {
        "campaign_id": cid, "wp_id": "WP-1", "decision": "approve"})
    assert status == 200 and data["status"] == "applied"
    assert _journal_json(root, cid)["wp_records"]["WP-1"]["gate_decision"]["decision"] \
        == "approve"

    _edit_wp(root, cid, "WP-2", status="gated")
    status, data = gui.post("/api/campaign/gate", {
        "campaign_id": cid, "wp_id": "WP-2", "decision": "reject",
        "reason": "the docs contradict the API"})
    assert status == 200 and data["status"] == "failed"
    saved = _journal_json(root, cid)["plan"]["work_packages"][1]
    assert saved["status"] == "failed"
    assert "the docs contradict the API" in saved["error"]

    status, data = gui.post("/api/campaign/gate", {
        "campaign_id": cid, "wp_id": "WP-1", "decision": "approve"})
    assert status == 409                              # not gated any more

    status, data = gui.post("/api/campaign/gate", {
        "campaign_id": cid, "wp_id": "WP-1", "decision": "maybe"})
    assert status == 400


def test_gate_decisions_fire_channel_alerts_when_channels_are_selected(
        gui, tmp_path, monkeypatch):
    import pedacito.channels as channels_mod
    root = _project(tmp_path, monkeypatch)
    cid = _seed(root)
    _edit_wp(root, cid, "WP-1", status="gated")
    sent = []

    def fake_notify(spec, event, payload, *, cfg=None):
        sent.append((spec, event, dict(payload)))
        return {"desk": "sent"}

    monkeypatch.setattr(channels_mod, "notify_campaign_event", fake_notify)
    status, data = gui.post("/api/campaign/gate", {
        "campaign_id": cid, "wp_id": "WP-1", "decision": "reject",
        "reason": "needs a rewrite", "channels": ["desk"]})
    assert status == 200
    assert data["notified"] == {"desk": "sent"}
    assert sent and sent[0][0] == ["desk"] and sent[0][1] == "gate_decided"
    assert sent[0][2]["decision"] == "reject" and sent[0][2]["reason"] == "needs a rewrite"

    _edit_wp(root, cid, "WP-2", status="gated")
    sent.clear()
    status, data = gui.post("/api/campaign/gate", {
        "campaign_id": cid, "wp_id": "WP-2", "decision": "approve"})
    assert status == 200 and data["notified"] == {} and sent == []


def test_restore_checkpoint_rolls_the_workspace_back(gui, tmp_path, monkeypatch):
    root = _project(tmp_path, monkeypatch)
    target = root / "app.py"
    target.write_text("before\n", encoding="utf-8")
    cp = checkpoints.create_checkpoint(root, label="campaign:WP-1")
    cid = _seed(root)
    _edit_wp(root, cid, "WP-1", status="failed", checkpoint_id=cp["id"])
    target.write_text("after the failed package\n", encoding="utf-8")

    status, data = gui.post("/api/campaign/restore", {
        "campaign_id": cid, "wp_id": "WP-1"})
    assert status == 200 and data["checkpoint_id"] == cp["id"]
    assert target.read_text(encoding="utf-8") == "before\n"
    assert data["status"] == "pending"
    assert _journal_json(root, cid)["plan"]["work_packages"][0]["status"] == "pending"

    status, data = gui.post("/api/campaign/restore", {
        "campaign_id": cid, "wp_id": "WP-2"})
    assert status == 409 and "no checkpoint" in data["detail"]


def test_takeover_pauses_records_the_wp_and_resume_clears_it(gui, tmp_path, monkeypatch):
    root = _project(tmp_path, monkeypatch)
    cid = _seed(root)
    _edit_wp(root, cid, "WP-1", status="failed",
             session_branch_id="wp-WP-1-branch",
             worktree_path=str(root / ".pedacito" / "wt" / "WP-1"),
             checkpoint_id="cp_green")
    status, data = gui.post("/api/campaign/takeover", {
        "campaign_id": cid, "wp_id": "WP-1"})
    assert status == 200 and data["resume_banner"] is True
    assert data["mode"] == "task_diff" and data["takeover_wp_id"] == "WP-1"
    assert data["session_branch_id"] == "wp-WP-1-branch"
    assert data["worktree_path"].endswith("WP-1")
    assert data["checkpoint_id"] == "cp_green"
    assert data["work_package"]["wp_id"] == "WP-1"
    saved = _journal_json(root, cid)
    assert saved["status"] == "paused" and saved["takeover_wp_id"] == "WP-1"

    status, detail = gui.get(f"/api/campaign/detail?id={cid}")
    assert detail["campaign"]["takeover_wp_id"] == "WP-1"
    assert detail["campaign"]["status"] == "paused"

    status, data = gui.post("/api/campaign/resume", {"campaign_id": cid})
    assert status == 200 and data["cleared_takeover_wp_id"] == "WP-1"
    assert _journal_json(root, cid)["takeover_wp_id"] == ""

    status, data = gui.post("/api/campaign/takeover", {
        "campaign_id": cid, "wp_id": "WP-404"})
    assert status == 404


# ------------------------------------------------------------------- CLI ----

def test_a_paused_campaign_refuses_run_until_resumed(tmp_path, monkeypatch):
    from pedacito.cli import cmd_campaign
    root = tmp_path / "proj"
    root.mkdir()
    cid = cockpit.plan_campaign_action(root, "goal")["campaign_id"]
    cockpit.approve_campaign(root, cid)
    cockpit.pause_campaign(root, cid)
    journal = load_campaign_journal(root, cid)
    args = SimpleNamespace(root=str(root), allow_unsafe_self_edit=False,
                           channels=None, json=False)
    errors = io.StringIO()
    monkeypatch.setattr(sys, "stderr", errors)
    assert cmd_campaign._campaign_execute(args, journal, resume=False) == 3
    assert "is paused" in errors.getvalue()
    assert journal.status == "paused"


# ------------------------------------------------- CAMPAIGN-01 / CAMPAIGN-03 --

def test_plan_campaign_action_infers_js_dependencies(tmp_path, monkeypatch):
    from pedacito import chunker_ts
    if not chunker_ts.TS_AVAILABLE:
        pytest.skip("tree-sitter unavailable (JS import extraction degrades)")
    root = tmp_path / "proj"
    root.mkdir()
    (root / "a.js").write_text("export const a = 1;\n", encoding="utf-8")
    (root / "b.js").write_text(
        'import { a } from "./a.js";\nexport const b = a;\n', encoding="utf-8")
    (root / "c.js").write_text(
        'import { b } from "./b.js";\nexport const c = b;\n', encoding="utf-8")
    out = cockpit.plan_campaign_action(root, "wire", [
        {"wp_id": "WP-1", "target_files": ["a.js"]},
        {"wp_id": "WP-2", "target_files": ["b.js"]},
        {"wp_id": "WP-3", "target_files": ["c.js"]},
    ])
    journal = load_campaign_journal(root, out["campaign_id"])
    by_id = {w.wp_id: w for w in journal.plan.work_packages}
    assert by_id["WP-2"].dependencies == ["WP-1"]
    assert by_id["WP-3"].dependencies == ["WP-2"]


def _fake_executor_factory():
    def factory(cfg, *, index=None, enforcer=None):
        def executor(wp, ctx):
            ctx.ws.write("generated.txt", f"{wp.wp_id}\n")
            return {"ok": True, "summary": f"{wp.wp_id} applied",
                    "changed_files": ["generated.txt"]}
        return executor
    return factory


def test_api_campaign_run_wires_the_real_executor(gui, tmp_path, monkeypatch):
    import pedacito.campaign as campaign_mod
    root = _project(tmp_path, monkeypatch)
    cid = _seed(root)
    status, data = gui.post("/api/campaign/approve", {"campaign_id": cid})
    assert status == 200

    monkeypatch.setattr(campaign_mod, "build_agent_wp_executor",
                        _fake_executor_factory())
    status, data = gui.post("/api/campaign/run", {"campaign_id": cid})
    assert status == 200 and data["ok"] is True
    assert data["started"] is True and data["async"] is True
    assert data["campaign_id"] == cid and data["job_id"]
    job = core.STATE.job
    assert job is not None and job.thread is not None
    job.thread.join(timeout=5)
    assert not job.thread.is_alive()

    status, detail = gui.get(f"/api/campaign/detail?id={cid}")
    assert status == 200
    # WP-9627 Repair 1: no authoritative checks ran, so the journal must not
    # claim completed and the canonical verdict stays Implemented.
    assert detail["campaign"]["status"] == "failed"
    assert detail["verdict"]["state"] == "Implemented"
    assert [wp["status"] for wp in detail["work_packages"]] == [
        "applied", "applied"]
    assert (root / "generated.txt").is_file()

    # A run on an unapproved plan is refused synchronously before spawning.
    cid2 = _seed(root)
    status, data = gui.post("/api/campaign/run", {"campaign_id": cid2})
    assert status == 409 and "not approved" in data["detail"]


def test_run_campaign_requires_approval_and_runs_pending(tmp_path, monkeypatch):
    import pedacito.campaign as campaign_mod
    root = tmp_path / "proj"
    root.mkdir()
    cid = cockpit.plan_campaign_action(root, "goal")["campaign_id"]
    with pytest.raises(cockpit.CockpitError):
        cockpit.run_campaign(root, cid)
    cockpit.approve_campaign(root, cid)
    monkeypatch.setattr(campaign_mod, "build_agent_wp_executor",
                        _fake_executor_factory())
    out = cockpit.run_campaign(root, cid)
    assert out["ok"] is False
    assert out["applied"] == ["WP-1"]
    assert out["verdict"]["state"] == "Implemented"
    assert (root / "generated.txt").is_file()


def test_run_campaign_persists_completed_journal_atomically(
        tmp_path, monkeypatch):
    """GUI-05 + WP-9627 Repair 1: `run_campaign` persists a terminal,
    populated journal and authoritatively verified verdict when its declared
    acceptance test actually passes; a newly added file invalidates it."""
    import pedacito.campaign as campaign_mod
    root = tmp_path / "proj"
    root.mkdir()
    test_cmd = ("python -c \"import pathlib; "
                "raise SystemExit(0 if pathlib.Path('generated.txt').is_file() else 1)\"")
    cid = cockpit.plan_campaign_action(root, "goal", [{
        "wp_id": "WP-1", "title": "WP-1", "target_files": ["generated.txt"],
        "test_command": test_cmd,
    }])["campaign_id"]
    cockpit.approve_campaign(root, cid)
    monkeypatch.setattr(campaign_mod, "build_agent_wp_executor",
                        _fake_executor_factory())
    out = cockpit.run_campaign(root, cid)
    assert out["ok"] is True and out["applied"] == ["WP-1"]
    assert out["verdict"]["state"] == "Verified"
    assert out["verdict"]["exit_code"] == 0

    journal = load_campaign_journal(root, cid)
    assert journal.status == "completed"
    assert len(journal.plan.work_packages) == 1
    wp = journal.plan.work_packages[0]
    assert wp.status == "applied"
    assert wp.checkpoint_id
    assert journal.wp_records["WP-1"]["status"] == "applied"
    assert journal.wp_records["WP-1"]["checkpoint_id"]

    store = cockpit.verdict_store(root, cid)
    assert store.evaluate("WP-1")["state"] == "Verified"
    # Newly added file on disk (no explicit record_file_change) invalidates
    # the whole-revision check and drops authoritative Verified.
    (root / "new_file.py").write_text("x = 1\n", encoding="utf-8")
    verdict = cockpit.campaign_verdict_payload(root, cid)
    assert verdict["state"] != "Verified"
    assert verdict["verified"] is False
    assert verdict["exit_code"] != 0


# ------------------------------------------------------------------- TUI ----

def _tui(tmp_path):
    return TuiSession(tmp_path, Config(), headless=True, stdout=io.StringIO())


def _lines(session) -> str:
    return "\n".join(line for _kind, line in session.transcript)


def test_tui_campaign_plan_approve_status_and_help(tmp_path):
    session = _tui(tmp_path)
    try:
        session.handle_line("/campaign plan wire the cockpit into the TUI")
        text = _lines(session)
        assert "planned" in text and "NOT approved" in text
        cid = re.search(r"camp_[0-9a-f]+", text).group(0)
        session.handle_line("/campaign")
        text = _lines(session)
        assert f"Campaign {cid} [pending] approved=no" in text
        assert "WP-1" in text and "STATUS" in text and "LEASE" in text
        session.handle_line(f"/campaign approve {cid}")
        assert load_campaign_journal(tmp_path, cid).plan.approved is True
        session.handle_line("/campaign list")
        assert cid in _lines(session)
    finally:
        session.close()


def test_tui_campaign_operator_commands_reach_the_journal(tmp_path):
    session = _tui(tmp_path)
    try:
        cid = _seed(tmp_path)
        session.handle_line(f"/campaign pause {cid}")
        assert _journal_json(tmp_path, cid)["status"] == "paused"
        session.handle_line(f"/campaign resume {cid}")
        assert _journal_json(tmp_path, cid)["status"] == "pending"
        session.handle_line(f"/campaign steer {cid} WP-1 keep the flags")
        assert _journal_json(tmp_path, cid)["plan"]["work_packages"][0]["micro_facts"][
            "operator_steer"] == "keep the flags"
        session.handle_line(f"/campaign reassign {cid} WP-2 worker_strong")
        assert _journal_json(tmp_path, cid)["plan"]["work_packages"][1]["profile_tier"] \
            == "worker_strong"
        _edit_wp(tmp_path, cid, "WP-1", status="gated")
        session.handle_line(f"/campaign gate {cid} WP-1 reject too risky")
        saved = _journal_json(tmp_path, cid)["plan"]["work_packages"][0]
        assert saved["status"] == "failed" and "too risky" in saved["error"]
        session.handle_line(f"/campaign takeover {cid} WP-2")
        assert _journal_json(tmp_path, cid)["takeover_wp_id"] == "WP-2"
        text = _lines(session)
        assert "Campaign" in text and "takeover" in text
    finally:
        session.close()


def test_tui_campaign_restore_and_error_paths(tmp_path):
    session = _tui(tmp_path)
    try:
        target = tmp_path / "app.py"
        target.write_text("kept\n", encoding="utf-8")
        cp = checkpoints.create_checkpoint(tmp_path, label="campaign:WP-1")
        cid = _seed(tmp_path)
        _edit_wp(tmp_path, cid, "WP-1", status="failed", checkpoint_id=cp["id"])
        target.write_text("broken\n", encoding="utf-8")
        session.handle_line(f"/campaign restore {cid} WP-1")
        assert target.read_text(encoding="utf-8") == "kept\n"
        assert "rolled back to checkpoint" in _lines(session)

        session.handle_line("/campaign steer")
        session.handle_line("/campaign gate " + cid + " WP-1 maybe")
        session.handle_line("/campaign approve camp_missing")
        text = _lines(session)
        assert "Usage: /campaign steer" in text
        assert "Usage: /campaign gate" in text
        assert "no campaign journal" in text
    finally:
        session.close()


def test_tui_campaign_run_wires_the_real_executor(tmp_path, monkeypatch):
    import pedacito.campaign as campaign_mod
    cid = _seed(tmp_path)
    cockpit.approve_campaign(tmp_path, cid)
    monkeypatch.setattr(campaign_mod, "build_agent_wp_executor",
                        _fake_executor_factory())
    session = _tui(tmp_path)
    try:
        session.handle_line(f"/campaign run {cid}")
        text = _lines(session)
        assert "applied 2, failed 0" in text
        assert (tmp_path / "generated.txt").is_file()
    finally:
        session.close()


def test_tui_campaign_without_campaigns_says_so(tmp_path):
    session = _tui(tmp_path)
    try:
        session.handle_line("/campaign")
        assert "No campaigns yet" in _lines(session)
    finally:
        session.close()


def test_tui_dag_table_is_compact_and_plain(tmp_path):
    from pedacito.tui import render
    from pedacito.i18n import t
    cid = _seed(tmp_path)
    detail = cockpit.detail_payload(tmp_path, cid)
    lines = render.campaign_dag_lines(detail, lambda key, **kw: t(
        f"tui.campaign.{key}", lang="en", **kw))
    text = "\n".join(lines)
    assert lines[0].startswith(f"Campaign {cid} [pending]")
    assert "WP-1" in text and "WP-2" in text
    assert "burn: cost $" in text and "leases: none" in text
    assert all(ord(ch) < 0x2500 for ch in text)   # no box-drawing glyphs


# ----------------------------------------------------------- static assets ---

def test_campaign_view_exists_and_is_wired_into_index():
    view = STATIC / "views" / "campaign.js"
    assert view.is_file()
    index = (STATIC / "index.html").read_text(encoding="utf-8")
    assert '<script type="module" src="/static/views/campaign.js"></script>' in index
    app = (STATIC / "app.js").read_text(encoding="utf-8")
    assert "views/campaign.js" in app and "CampaignTab" in app
    assert "['campaign'," in app


@pytest.mark.parametrize("rel", [
    "views/campaign.js", "index.html", "app.css",
])
def test_campaign_assets_load_nothing_from_the_network(rel):
    text = (STATIC / rel).read_text(encoding="utf-8")
    if rel == "app.css":
        text = text[text.index("Live Campaign Cockpit"):]
    assert not re.search(r"https?://|//cdn\.|unpkg|jsdelivr", text), rel


def test_campaign_view_renders_every_operator_action_label():
    text = (STATIC / "views" / "campaign.js").read_text(encoding="utf-8")
    for key in ("act_approve_plan", "act_pause", "act_resume", "act_steer",
                "act_reassign", "act_gate_approve", "act_gate_reject",
                "act_restore", "act_takeover", "open_checkpoints",
                "open_trace", "open_review", "open_blackboard",
                "open_sessions", "banner_resume"):
        assert f"'{key}'" in text, key
