"""WP-9201-B1 real-boundary regressions: durable crash-resume + orphan
worktree cleanup, GUI/TUI campaign gate wiring and restored-campaign resume,
dirty-tree watch execution, and detached background servers under bwrap.
"""
from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import campaign_cockpit as cockpit
from pedacito import campaign_journal as cjournal
from pedacito import checkpoints, config as config_mod, journal, processes, scheduler, watcher
from pedacito import worktree as worktree_mod
from pedacito.config import Config
from test_gui import gui  # noqa: F401,E402  (shared real HTTP GUI fixture)

pytestmark = pytest.mark.skipif(not shutil.which("git"), reason="git not installed")


def _repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.email", "a@b.c"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "test"], cwd=root, check=True)
    (root / "a.txt").write_text("hello\n", encoding="utf-8")
    (root / "gamma.py").write_text("GAMMA = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=root, check=True)
    return root


def _branch_exists(root: Path, branch: str) -> bool:
    out = subprocess.run(["git", "branch", "--list", branch], cwd=root,
                         capture_output=True, text=True, encoding="utf-8",
                         check=True).stdout
    return bool(out.strip())


def _dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait(timeout=10)
    return proc.pid


def _pid_is_zombie(pid: int) -> bool:
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except OSError:
        return False
    rest = raw[raw.rfind(")") + 2:].split()
    return bool(rest) and rest[0] == "Z"


def _host_pids_with_marker(marker: str) -> list[int]:
    out = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            cmdline = (entry / "cmdline").read_bytes().replace(b"\0", b" ")
        except OSError:
            continue
        if marker.encode() in cmdline:
            try:
                stat = (entry / "stat").read_text(encoding="utf-8")
                if stat[stat.rfind(")") + 2:].split()[0] == "Z":
                    continue
            except OSError:
                continue
            out.append(int(entry.name))
    return out


# ----------------------------------------------------------------- journal resume


def test_journal_resume_reconciles_completed_step_boundary(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    target = root / "a.txt"
    target.write_text("original\n", encoding="utf-8")
    task = journal.TaskJournal(root, "resume me", session_id="ses_resume")
    cp = checkpoints.create_checkpoint(root, "baseline", mode="task",
                                       wal_id=task.wal_id)
    task.append("task_start", task="resume me")
    task.append("checkpoint", checkpoint_id=cp["id"], phase="pre")
    task.append("step", steps=1, completed=1)
    target.write_text("partial ambiguous edit\n", encoding="utf-8")

    preview = journal.recover(root, task.wal_id, action="resume", dry_run=True)
    assert preview["ok"] is True and preview["resumable"] is True
    assert preview["code"] == "resume_preview"
    assert preview["checkpoint_id"] == cp["id"]
    assert target.read_text(encoding="utf-8") == "partial ambiguous edit\n"

    applied = journal.recover(root, task.wal_id, action="resume", dry_run=False)
    assert applied["ok"] is True and applied["code"] == "resume_applied"
    assert applied["restored_checkpoint"] == cp["id"]
    assert target.read_text(encoding="utf-8") == "original\n"
    recs = journal.read_journal(task.path)
    assert recs[-1].kind == "task_end" and recs[-1].data["status"] == "resumed"
    assert journal.list_recovery(root) == []


def test_journal_resume_requires_completed_step_boundary(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    task = journal.TaskJournal(root, "pre only", session_id="ses_pre")
    cp = checkpoints.create_checkpoint(root, "baseline", mode="task",
                                       wal_id=task.wal_id)
    task.append("task_start")
    task.append("checkpoint", checkpoint_id=cp["id"], phase="pre")
    result = journal.recover(root, task.wal_id, action="resume", dry_run=False)
    assert result["ok"] is False
    assert result["code"] == "resume_unavailable"
    assert "completed-step boundary" in result["reason"]
    assert journal.read_journal(task.path)[-1].kind == "checkpoint"


# --------------------------------------------------------------- orphan worktrees


def test_journal_cleanup_removes_dead_owner_worktree_and_branch(tmp_path):
    root = _repo(tmp_path / "proj")
    handle = worktree_mod.create_session_worktree(
        root, "orphan", session_id="ses_orphan")
    state = handle.path / ".pedacito" / "sessions_state" / "ses_orphan"
    worktree_mod.record_owner_pid(state, pid=_dead_pid(), session_id="ses_orphan")
    task = journal.TaskJournal(root, "orphan task", session_id="ses_orphan")
    task.append("task_start")
    task.append("checkpoint", worktree=str(handle.path),
                worktree_branch=handle.branch)

    preview = journal.recover(root, task.wal_id, action="cleanup", dry_run=True)
    assert preview["ok"] is True and preview["code"] == "cleanup_preview"
    assert handle.path.exists() and _branch_exists(root, handle.branch)

    applied = journal.recover(root, task.wal_id, action="cleanup", dry_run=False)
    assert applied["ok"] is True and applied["code"] == "cleanup_applied"
    assert not handle.path.exists()
    assert not _branch_exists(root, handle.branch)
    recs = journal.read_journal(task.path)
    assert recs[-1].kind == "task_end" and recs[-1].data["status"] == "cleaned_up"
    assert journal.list_recovery(root) == []


def test_journal_cleanup_refuses_live_owner_worktree(tmp_path):
    root = _repo(tmp_path / "proj")
    handle = worktree_mod.create_session_worktree(
        root, "live", session_id="ses_live")
    worktree_mod.record_owner_pid(handle.state_path, pid=os.getpid(),
                                  session_id="ses_live")
    task = journal.TaskJournal(root, "live task", session_id="ses_live")
    task.append("task_start")
    task.append("checkpoint", worktree=str(handle.path),
                worktree_branch=handle.branch)
    result = journal.recover(root, task.wal_id, action="cleanup", dry_run=False)
    assert result["ok"] is False
    assert result["code"] == "cleanup_unavailable"
    assert "alive" in result["detail"]
    assert handle.path.exists() and _branch_exists(root, handle.branch)
    assert journal.read_journal(task.path)[-1].kind == "checkpoint"
    worktree_mod.remove_session_worktree(handle, force=True, delete_branch=True)


def test_campaign_prepare_resume_cleans_worktree_and_branch_on_disk(tmp_path):
    root = _repo(tmp_path / "proj")
    handle = worktree_mod.create_session_worktree(
        root, "campaign-WP-2", session_id="wp-WP-2")
    plan = cockpit.plan_campaign_action(
        root, "freeze",
        [{"wp_id": "WP-1", "title": "one", "target_files": ["a.txt"]},
         {"wp_id": "WP-2", "title": "two", "target_files": ["gamma.py"]}],
    )
    cid = plan["campaign_id"]
    loaded = cjournal.load_campaign_journal(root, cid)
    wps = {w.wp_id: w for w in loaded.plan.work_packages}
    wps["WP-1"].status = "applied"
    wps["WP-1"].checkpoint_id = "cp_1"
    loaded.record_wp(wps["WP-1"])
    wps["WP-2"].status = "running"
    wps["WP-2"].checkpoint_id = "cp_2"
    wps["WP-2"].worktree_path = str(handle.path)
    wps["WP-2"].worktree_branch = handle.branch
    loaded.record_wp(wps["WP-2"])
    loaded.status = "running"
    loaded.save()

    reloaded = cjournal.load_campaign_journal(root, cid)
    result = cjournal.prepare_resume(reloaded)
    assert result["rolled_back"] == ["WP-2"]
    assert str(handle.path) in result["cleaned_worktrees"]
    assert not handle.path.exists()
    assert not _branch_exists(root, handle.branch)
    assert result["cleanup_errors"] == []
    assert reloaded.status == "pending"


# ------------------------------------------------------- campaign cockpit fixes


def test_cockpit_run_campaign_enforces_real_gate_hook(tmp_path, monkeypatch):
    from pedacito import campaign_gates

    root = tmp_path / "proj"
    root.mkdir()
    test_cmd = (
        "python -c \"import pathlib; p = pathlib.Path('a.txt'); "
        "raise SystemExit(0 if p.is_file() and "
        "p.read_text(encoding='utf-8').strip() == 'changed' else 1)\"")
    cid = cockpit.plan_campaign_action(
        root, "gate it", [{"wp_id": "WP-1", "title": "edit a",
                           "target_files": ["a.txt"],
                           "test_command": test_cmd}])["campaign_id"]
    cockpit.approve_campaign(root, cid)
    cfg = Config()
    cfg.profiles = {"mock": {"base_url": "http://127.0.0.1:1/v1",
                             "model": "mock"}}
    cfg.active_profile = "mock"

    monkeypatch.setattr(
        campaign_gates, "_default_llm_caller",
        lambda cfg, profile: (
            lambda messages, max_tokens, schema, tools:
            '{"verdict":"approved","reasons":["ok"],"risk_level":"low"}'))

    def executor(wp, ctx):
        ctx.ws.write("a.txt", "changed\n")
        return {"ok": True, "summary": "edited", "changed_files": ["a.txt"]}

    out = cockpit.run_campaign(root, cid, cfg=cfg, wp_executor=executor)
    assert out["ok"] is True
    assert out["verdict"]["state"] == "Verified"
    loaded = cjournal.load_campaign_journal(root, cid)
    rec = loaded.wp_records["WP-1"]
    assert rec["gate_decision"] and rec["gate_decision"]["verdict"] == "approved"
    assert loaded.plan.work_packages[0].status == "applied"


def test_restore_checkpoint_reopens_completed_campaign_for_resume(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    target = root / "a.txt"
    target.write_text("v0\n", encoding="utf-8")
    test_cmd = (
        "python -c \"import pathlib; p = pathlib.Path('a.txt'); "
        "raise SystemExit(0 if p.is_file() and "
        "p.read_text(encoding='utf-8').strip() == 'v1' else 1)\"")
    cid = cockpit.plan_campaign_action(
        root, "restore me", [{"wp_id": "WP-1", "title": "edit",
                              "target_files": ["a.txt"],
                              "test_command": test_cmd}])["campaign_id"]
    cockpit.approve_campaign(root, cid)

    def executor(wp, ctx):
        ctx.ws.write("a.txt", "v1\n")
        return {"ok": True, "summary": "edited", "changed_files": ["a.txt"]}

    first = cockpit.run_campaign(root, cid, wp_executor=executor)
    assert first["ok"] is True
    assert first["verdict"]["state"] == "Verified"
    loaded = cjournal.load_campaign_journal(root, cid)
    assert loaded.status == "completed"

    restored = cockpit.restore_campaign_checkpoint(root, cid, "WP-1")
    assert restored["status"] == "pending"
    assert restored["campaign_status"] == "pending"
    assert target.read_text(encoding="utf-8") == "v0\n"
    assert cjournal.load_campaign_journal(root, cid).status == "pending"

    resumed = cockpit.resume_campaign(root, cid)
    assert resumed["ok"] is True and resumed["status"] == "pending"
    second = cockpit.run_campaign(root, cid, wp_executor=executor)
    assert second["ok"] is True and second["applied"] == ["WP-1"]
    assert second["verdict"]["state"] == "Verified"
    assert cjournal.load_campaign_journal(root, cid).status == "completed"

    # A truly completed campaign with no pending work is still refused.
    with pytest.raises(cockpit.CockpitError) as exc:
        cockpit.resume_campaign(root, cid)
    assert exc.value.status == 409 and "completed" in exc.value.detail


# ------------------------------------------------------------- watcher dirty tree


def test_watch_once_carries_newly_edited_dirty_git_tree(tmp_path, monkeypatch):
    root = _repo(tmp_path / "proj")
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(scheduler.sandbox, "enforce_unattended_gate",
                        lambda *a, **k: None)
    cfg = Config()
    cfg.log_events = False
    cfg.log_sessions = False
    seen = {}

    def runner(workdir, task, cfg_, **kw):
        seen["workdir"] = Path(workdir)
        seen["gamma"] = (Path(workdir) / "gamma.py").read_text(encoding="utf-8")
        return {"ok": True, "output": "done", "cost_usd": 0.0}

    rule = watcher.WatchRule("w", str(root), ("*.py",), (), "edit gamma",
                             debounce_ms=1, max_minutes=1.0)
    before = watcher.snapshot(root, patterns=rule.patterns)
    (root / "gamma.py").write_text("GAMMA = 7\n", encoding="utf-8")
    after = watcher.snapshot(root, patterns=rule.patterns)

    snaps = iter([before, after])
    # Plan 06: watcher triggers default to observe (zero side effects). This
    # regression exercises the dirty-tree carry path explicitly dispatched
    # active, so it opts into trigger_mode="active".
    out = watcher.watch_once(
        rule, cfg, runner=runner, trigger_mode="active", _sleep=lambda s: None,
        _snapshot=lambda *a, **k: next(snaps))
    assert out["fired"] is True and out["changed"] == ["gamma.py"]
    assert out["outcome"]["ok"] is True
    assert seen["gamma"] == "GAMMA = 7\n"
    assert Path(out["outcome"]["worktree"]) != root.resolve()
    # The user's own dirty edit is restored untouched in the root checkout.
    assert (root / "gamma.py").read_text(encoding="utf-8") == "GAMMA = 7\n"
    assert not Path(out["outcome"]["worktree"]).exists()


# ------------------------------------------------------- background servers


def _wait_gone(pid: int, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except OSError:
            return True
        if _pid_is_zombie(pid):
            return True
        time.sleep(0.05)
    return False


_NEED_BWRAP = pytest.mark.skipif(
    sys.platform != "linux" or not shutil.which("bwrap"),
    reason="Linux bwrap not installed")


@_NEED_BWRAP
def test_cli_serve_survives_exit_under_bwrap_and_stops_cleanly(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    cfg_file = tmp_path / "cfg.toml"
    cfg_file.write_text("", encoding="utf-8")
    marker = "cli-bg-marker-9201b1"
    code = ("import time; print('cli-bg-ready', flush=True); time.sleep(60)  # "
            + marker)
    argv = [sys.executable, "-m", "pedacito", "serve",
            "--root", str(root), "--name", "clibg", "--wait", "0.5",
            "--config", str(cfg_file), "--",
            sys.executable, "-u", "-c", code]
    env = dict(os.environ)
    env["PEDACITO_CHECK_FOR_UPDATES"] = "false"
    # A dev checkout runs without an installed package: make
    # `python -m pedacito` resolvable from the temp cwd (CI installs the
    # package, so the extra PYTHONPATH prefix is harmless there).
    repo = str(Path(__file__).resolve().parents[1])
    env["PYTHONPATH"] = os.pathsep.join(
        p for p in (repo, env.get("PYTHONPATH", "")) if p)
    proc = subprocess.run(argv, cwd=str(tmp_path), env=env,
                          capture_output=True, text=True, encoding="utf-8",
                          timeout=30)
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert "clibg [running]" in proc.stdout
    rec = next(r for r in processes.list_procs(root) if r["name"] == "clibg")
    pid = int(rec["pid"])
    time.sleep(1.2)
    listed = {r["name"]: r for r in processes.list_procs(root)}
    assert listed["clibg"]["status"] == "running"
    assert not _pid_is_zombie(pid)
    try:
        stopped = processes.stop(root, "clibg")
        assert stopped.startswith("stopped clibg")
        assert _wait_gone(pid)
        assert not _pid_is_zombie(pid)
        deadline = time.monotonic() + 3.0
        while _host_pids_with_marker(marker) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert _host_pids_with_marker(marker) == []
    finally:
        processes.stop(root, "clibg")


@_NEED_BWRAP
def test_gui_procs_start_survives_request_thread_under_bwrap(
        gui, tmp_path, monkeypatch):  # noqa: F811
    from pedacito.gui import core
    root = tmp_path / "proj"
    root.mkdir()
    monkeypatch.setattr(core.STATE, "root", root)
    with core.STATE.lock:
        core.STATE.cfg = Config()
    marker = "gui-bg-marker-9201b1"
    code = ("import time; print('gui-bg-ready', flush=True); time.sleep(60)  # "
            + marker)
    command = shlex.join([sys.executable, "-u", "-c", code])
    status, data = gui.post("/api/procs", {
        "action": "start", "name": "guibg", "command": command})
    assert status == 200 and data["ok"] is True, data
    pid = int(data["process"]["pid"])
    time.sleep(1.2)
    listed = {r["name"]: r for r in processes.list_procs(root)}
    assert listed["guibg"]["status"] == "running", listed
    assert not _pid_is_zombie(pid)
    try:
        status, stopped = gui.post("/api/procs", {
            "action": "stop", "name": "guibg"})
        assert status == 200 and stopped["ok"] is True
        assert _wait_gone(pid)
        assert not _pid_is_zombie(pid)
        deadline = time.monotonic() + 3.0
        while _host_pids_with_marker(marker) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert _host_pids_with_marker(marker) == []
        assert not any(r["status"] == "running"
                       for r in processes.list_procs(root))
    finally:
        processes.stop(root, "guibg")
