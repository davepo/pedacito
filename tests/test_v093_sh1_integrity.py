"""RP-04 / SH-1 integrity regressions.

Covers campaign crash-resume orphan worktree/branch cleanup (including the
pre-journal-save SIGKILL window), durable permission event persistence on disk,
prompt daemon shutdown while parked on ``waiting_permission``, and the
top-level handoff report ``status`` field.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import campaign_cockpit as cockpit  # noqa: E402
from pedacito import campaign_journal as cjournal  # noqa: E402
from pedacito import daemon, events, worktree as worktree_mod  # noqa: E402
from pedacito.campaign import (  # noqa: E402
    CampaignRunner,
    WorkPackage,
    approve_plan,
    plan_campaign,
)
from pedacito.config import Config  # noqa: E402

_HAS_GIT = shutil.which("git") is not None
gitmark = pytest.mark.skipif(not _HAS_GIT, reason="git is not installed")


def _repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.email", "a@b.c"], cwd=root,
                   check=True)
    subprocess.run(["git", "config", "user.name", "test"], cwd=root,
                   check=True)
    subprocess.run(["git", "branch", "-M", "feature"], cwd=root, check=True)
    (root / "a.txt").write_text("hello\n", encoding="utf-8")
    (root / "gamma.py").write_text("GAMMA = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=root, check=True)
    return root


def _branch_exists(root: Path, branch: str) -> bool:
    out = subprocess.run(
        ["git", "branch", "--list", branch], cwd=root, capture_output=True,
        text=True, encoding="utf-8", check=True).stdout
    return bool(out.strip())


def _request(info, method, path, body=None, *, token=None, timeout=4.0):
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if token is not None:
        headers["X-Pedacito-Token"] = token
    req = urllib.request.Request(
        str(info["url"]).rstrip("/") + path, data=data, headers=headers,
        method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as response:
            raw = response.read()
            status = int(getattr(response, "status", 200) or 200)
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        status = int(exc.code)
    payload = json.loads(raw.decode("utf-8")) if raw else {}
    return status, payload


@gitmark
def test_campaign_resume_scans_orphan_worktree_and_branch(tmp_path):
    root = _repo(tmp_path / "proj")
    handle = worktree_mod.create_session_worktree(
        root, "campaign-WP-2", session_id="wp-WP-2")
    assert handle.path.name.startswith("campaign-WP-2-")
    assert handle.branch.startswith("pedacito/campaign-WP-2-")

    plan = cockpit.plan_campaign_action(
        root, "orphan resume",
        [{"wp_id": "WP-1", "title": "one", "target_files": ["a.txt"]},
         {"wp_id": "WP-2", "title": "two", "target_files": ["gamma.py"]}],
    )
    cid = plan["campaign_id"]
    loaded = cjournal.load_campaign_journal(root, cid)
    wps = {w.wp_id: w for w in loaded.plan.work_packages}
    wps["WP-1"].status = "applied"
    wps["WP-1"].checkpoint_id = "cp_1"
    loaded.record_wp(wps["WP-1"])
    # Simulate SIGKILL in the window before the journal persisted worktree
    # fields: status is running, checkpoint is green, worktree fields are None.
    wps["WP-2"].status = "running"
    wps["WP-2"].checkpoint_id = "cp_2"
    wps["WP-2"].worktree_path = None
    wps["WP-2"].worktree_branch = None
    loaded.record_wp(wps["WP-2"])
    loaded.status = "running"
    loaded.save()

    reloaded = cjournal.load_campaign_journal(root, cid)
    result = cjournal.prepare_resume(reloaded)

    assert result["rolled_back"] == ["WP-2"]
    assert str(handle.path) in result["cleaned_worktrees"]
    assert handle.branch in result["cleaned_branches"]
    assert not handle.path.exists()
    assert not _branch_exists(root, handle.branch)
    assert result["cleanup_errors"] == []
    porcelain = subprocess.run(
        ["git", "worktree", "list", "--porcelain"], cwd=root,
        capture_output=True, text=True, encoding="utf-8", check=True).stdout
    assert str(handle.path) not in porcelain
    wps_after = {w.wp_id: w for w in reloaded.plan.work_packages}
    assert wps_after["WP-2"].status == "pending"
    assert wps_after["WP-2"].checkpoint_id is None


@gitmark
def test_worktree_execute_persists_worktree_fields_before_execute(tmp_path):
    root = _repo(tmp_path / "proj")
    plan = plan_campaign(
        "hook order",
        [WorkPackage("WP-1", target_files=["a.txt"])],
        project_root=root, is_git=True, use_worktrees=True)
    approve_plan(plan)

    snapshots: list[dict] = []
    wp_events: list[tuple[str, str]] = []
    execute_state: dict = {}

    def hook(_plan, wp, _event):
        snapshots.append({
            "status": wp.status,
            "checkpoint_id": wp.checkpoint_id,
            "worktree_path": wp.worktree_path,
            "worktree_branch": wp.worktree_branch,
        })

    def event_callback(name, wp, _data=None):
        if name == "wp_start":
            wp_events.append((name, wp.status))

    def executor(wp, ctx):
        execute_state["snapshots"] = [dict(s) for s in snapshots]
        execute_state["path"] = wp.worktree_path
        execute_state["branch"] = wp.worktree_branch
        ctx.ws.write("a.txt", "changed\n")
        return {"ok": True, "summary": "edited"}

    runner = CampaignRunner(
        plan, cfg=Config(), wp_executor=executor, journal_hook=hook,
        event_callback=event_callback)
    result = runner.run()

    assert result["ok"] is True
    assert wp_events and wp_events[0] == ("wp_start", "running")
    assert execute_state["path"] and execute_state["branch"]
    before = execute_state["snapshots"]
    assert any(s["checkpoint_id"] for s in before)
    assert any(
        s["worktree_path"] == execute_state["path"]
        and s["worktree_branch"] == execute_state["branch"]
        for s in before
    )


def test_session_event_bus_persists_permission_events_with_session_id(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    log = events.EventLog(root, enabled=True)
    bus = events.SessionEventBus("ses_perm", sink=log)

    bus.emit("permission_request", session_id="ses_perm",
             request_id="perm-1", category="shell", detail="echo hi")
    bus.emit("permission_decision", session_id="ses_perm",
             request_id="perm-1", category="shell", decision="allow")

    files = sorted((root / ".pedacito" / "events").glob("*.jsonl"))
    assert files
    records = [
        json.loads(line)
        for line in files[0].read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    by_kind = {r.get("kind"): r for r in records}
    assert "permission_request" in by_kind
    assert "permission_decision" in by_kind
    assert by_kind["permission_request"]["request_id"] == "perm-1"
    assert by_kind["permission_decision"]["decision"] == "allow"


def test_daemon_stop_cancels_parked_permission_prompt_promptly(tmp_path):
    state = tmp_path / "state"
    srv = daemon.DaemonServer(state_dir=state)
    info = srv.start()
    try:
        root = tmp_path / "proj"
        root.mkdir()
        code, created = _request(
            info, "POST", "/v1/sessions",
            {"root": str(root), "background": True}, token=info["token"])
        assert code == 201, created
        sid = created["session_id"]
        ws = srv.get_session(sid)

        calls = {"turns": 0, "extra_turns": 0}
        started = threading.Event()

        def runner(ctx, task, apply_):
            calls["turns"] += 1
            started.set()
            allowed, _msg = ctx.permission_broker.request({
                "category": "shell", "detail": "echo hi", "key": "echo hi"})
            if not ctx.cancel_event.is_set() and not allowed:
                # A worker that misses cancellation would issue another turn.
                calls["extra_turns"] += 1
            return {"reply": "stopped", "changed_files": []}

        srv._runner = runner
        code, body = _request(
            info, "POST", f"/v1/sessions/{sid}/prompt",
            {"task": "needs approval", "background": True},
            token=info["token"])
        assert code in (200, 202), body
        assert started.wait(timeout=3.0)
        deadline = time.time() + 3.0
        while time.time() < deadline:
            if ws.state == "waiting_permission":
                break
            time.sleep(0.01)
        assert ws.state == "waiting_permission"
        assert ws.ctx.permission_broker.pending()

        started_at = time.monotonic()
        srv.stop(drain_timeout_s=2.0)
        elapsed = time.monotonic() - started_at

        assert elapsed < 1.5
        assert ws.ctx.cancel_event.is_set()
        assert calls["turns"] == 1
        assert calls["extra_turns"] == 0
        assert not (state / "daemon.json").exists()
    finally:
        try:
            srv.stop(drain_timeout_s=0.2)
        except Exception:
            pass


def test_handoff_report_to_dict_includes_journal_status(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    journal = cjournal.CampaignJournal(root, "camp-status", plan=None)
    journal.status = "completed"
    pipeline = cjournal.PostCampaignPipeline(
        test_runner=lambda cmd, _root: {"ok": True, "command": cmd})
    report = pipeline.run(journal)
    assert report.to_dict()["status"] == journal.status
    assert report.to_dict()["status"] == "completed"


def test_campaign_report_cli_json_includes_journal_status(
        tmp_path, monkeypatch, capsys):
    from pedacito.cli import dispatch

    monkeypatch.chdir(tmp_path)
    code = dispatch.main(["campaign", "plan", "Status omission regression", "--json"])
    assert code == 0
    campaign_id = json.loads(capsys.readouterr().out)["campaign_id"]
    assert dispatch.main(["campaign", "approve", campaign_id]) == 0
    capsys.readouterr()

    journal = cjournal.load_campaign_journal(tmp_path, campaign_id)
    journal.status = "completed"
    journal.save()

    code = dispatch.main(["campaign", "report", campaign_id, "--json"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "completed"
