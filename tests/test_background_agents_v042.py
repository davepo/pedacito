"""WP-4202A: background supervision, agent view backend and async command jobs.

Covers the exact interface contracts shipped in this work package:

* `max_parallel_sessions` (config field, EXEC_FIELDS, 1..16 clamp, starter).
* `WorkspaceSession` extended states and additive metadata fields.
* daemon `POST /v1/sessions/<id>/steer` and `GET /v1/sessions/<id>/diff`.
* daemon `max_parallel_sessions` enforcement (HTTP 429 when full).
* `processes.AsyncJobInfo` + start/poll/stop async jobs (redacted log tail).
* `tool_run` optional `background` / `job_id` / `job_action` parameters.
* GUI `/api/agents` backend routes (offline == empty list, never fails).
* `pdc agents` / `pdc sessions` CLI (offline == empty / "daemon not running").
"""
from __future__ import annotations

import json
import os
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

from pedacito import cli, daemon  # noqa: E402
from pedacito import processes  # noqa: E402
from pedacito.config import Config, EXEC_FIELDS  # noqa: E402


# --------------------------------------------------------------------------- #
# config: max_parallel_sessions
# --------------------------------------------------------------------------- #

def test_max_parallel_sessions_field_default_and_exec_field():
    assert Config().max_parallel_sessions == 3
    assert "max_parallel_sessions" in EXEC_FIELDS


def test_max_parallel_sessions_is_clamped_to_1_16(tmp_path):
    from pedacito import config as config_mod
    for bad in (0, -1, 17, 100):
        with pytest.raises(config_mod.ConfigError):
            config_mod.load(explicit=_write_cfg(tmp_path, bad),
                            require_hardware=False)
    for good in (1, 16):
        cfg = config_mod.load(explicit=_write_cfg(tmp_path, good),
                              require_hardware=False)
        assert cfg.max_parallel_sessions == good


def _write_cfg(tmp_path, value: int) -> Path:
    p = tmp_path / f"cfg_{value}.toml"
    p.write_text(f'max_parallel_sessions = {value}\n', encoding="utf-8")
    return p


def test_project_template_comments_max_parallel_sessions():
    from pedacito import config as config_mod
    text = config_mod.project_template()
    assert "# max_parallel_sessions" in text


def test_config_editor_range_guards_max_parallel_sessions():
    from pedacito import config_editor
    with pytest.raises(Exception, match="max_parallel_sessions"):
        config_editor.validate_text("max_parallel_sessions = 0\n")
    with pytest.raises(Exception, match="max_parallel_sessions"):
        config_editor.validate_text("max_parallel_sessions = 17\n")
    flat, _profiles = config_editor.validate_text("max_parallel_sessions = 4\n")
    assert flat["max_parallel_sessions"] == 4


# --------------------------------------------------------------------------- #
# WorkspaceSession states + metadata
# --------------------------------------------------------------------------- #

def test_session_states_and_additive_metadata_fields(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    ctx = _session_context(root)
    ws = daemon.WorkspaceSession(ctx=ctx)
    assert set(("idle", "running", "waiting_permission", "done", "failed",
                "draining", "closed")) <= set(daemon.DAEMON_SESSION_STATES)
    meta = ws.metadata()
    for field in ("task", "progress", "tokens", "cost_usd", "changed_files",
                  "error", "background"):
        assert field in meta, field
    assert meta["tokens"] == {"prompt": 0, "completion": 0, "total": 0}
    assert meta["progress"] == {"phase": "", "step": 0, "max_steps": 0}
    assert meta["cost_usd"] == 0.0
    assert meta["changed_files"] == []
    assert meta["background"] is False


def _session_context(root):
    from pedacito.session_ctx import SessionContext
    return SessionContext(root=root, cfg=Config(), mode="daemon")


# --------------------------------------------------------------------------- #
# daemon steer + diff + max_parallel over HTTP
# --------------------------------------------------------------------------- #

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


@pytest.fixture
def server(tmp_path):
    state = tmp_path / "state"
    cfg = Config()
    cfg.max_parallel_sessions = 2
    srv = daemon.DaemonServer(state_dir=state, cfg=cfg)
    info = srv.start()
    yield srv, info, state, tmp_path
    srv.stop()


def test_steer_queues_into_the_session_inbox(server):
    srv, info, _state, tmp_path = server
    root = tmp_path / "s"
    root.mkdir()
    code, created = _request(info, "POST", "/v1/sessions",
                             {"root": str(root)}, token=info["token"])
    assert code == 201
    sid = created["session_id"]
    code, body = _request(info, "POST", f"/v1/sessions/{sid}/steer",
                          {"message": "check sync.py first"},
                          token=info["token"])
    assert code == 200 and body["ok"] is True
    ws = srv.get_session(sid)
    assert ws.steering_inbox.get_nowait() == "check sync.py first"
    # Empty message is refused.
    code, body = _request(info, "POST", f"/v1/sessions/{sid}/steer",
                          {"message": "   "}, token=info["token"])
    assert code == 400


def test_diff_returns_redacted_unified_diff(server):
    srv, info, _state, tmp_path = server
    root = tmp_path / "d"
    root.mkdir()
    (root / "a.txt").write_text("hello\n", encoding="utf-8")
    code, created = _request(info, "POST", "/v1/sessions",
                             {"root": str(root)}, token=info["token"])
    assert code == 201
    sid = created["session_id"]
    code, body = _request(info, "GET", f"/v1/sessions/{sid}/diff",
                          token=info["token"])
    assert code == 200
    assert body["ok"] is True
    assert "changed_files" in body and "diff" in body


def test_diff_redacts_secret_looking_text(server):
    srv, info, _state, tmp_path = server
    root = tmp_path / "sec"
    root.mkdir()
    if not _git_repo(root):
        pytest.skip("git is not available")
    (root / "cfg.txt").write_text(
        'token = "sk-abcdefghijklmnopqrstuvwxyz123456"\n', encoding="utf-8")
    code, created = _request(info, "POST", "/v1/sessions",
                             {"root": str(root)}, token=info["token"])
    assert code == 201
    sid = created["session_id"]
    code, body = _request(info, "GET", f"/v1/sessions/{sid}/diff",
                          token=info["token"])
    assert code == 200
    assert "sk-abcdefghijklmnopqrstuvwxyz123456" not in body.get("diff", "")


def _git_repo(root: Path) -> bool:
    if not shutil.which("git"):
        return False
    env = {**os.environ,
           "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
    for i, cmd in enumerate([
            ["git", "init"],
            ["git", "config", "user.email", "t@example.com"],
            ["git", "config", "user.name", "t"],
            ["git", "add", "."],
            ["git", "commit", "-m", "init"],
    ]):
        if i == 3:
            (root / "README.md").write_text("init\n", encoding="utf-8")
        r = subprocess.run(cmd, cwd=str(root), shell=False,
                           capture_output=True, text=True, encoding="utf-8",
                           env=env)
        if r.returncode != 0:
            return False
    return True


def test_max_parallel_enforcement_returns_429(server):
    srv, info, _state, tmp_path = server
    started = threading.Event()
    release = threading.Event()

    def runner(ctx, task, apply_):
        started.set()
        release.wait(5)
        return {"reply": "done"}

    # Replace the runner to block the first two background sessions.
    srv._runner = runner
    root = tmp_path / "m"
    root.mkdir()
    code, a = _request(info, "POST", "/v1/sessions",
                       {"root": str(root), "background": True},
                       token=info["token"])
    assert code == 201
    code, b = _request(info, "POST", "/v1/sessions",
                       {"root": str(root), "background": True},
                       token=info["token"])
    assert code == 201
    code, _ = _request(info, "POST", f"/v1/sessions/{a['session_id']}/prompt",
                       {"task": "one", "background": True}, token=info["token"])
    assert code == 202
    code, _ = _request(info, "POST", f"/v1/sessions/{b['session_id']}/prompt",
                       {"task": "two", "background": True}, token=info["token"])
    assert code == 202
    assert started.wait(3)
    # A third background session is refused while two are running.
    code, c = _request(info, "POST", "/v1/sessions",
                       {"root": str(root), "background": True},
                       token=info["token"])
    assert code == 201
    code, body = _request(info, "POST", f"/v1/sessions/{c['session_id']}/prompt",
                          {"task": "three", "background": True},
                          token=info["token"])
    assert code == 429
    assert "max_parallel_sessions" in body["error"]
    release.set()
    for sid in (a["session_id"], b["session_id"]):
        deadline = time.time() + 3
        while time.time() < deadline:
            if srv.get_session(sid).state == "done":
                break
            time.sleep(0.02)


# --------------------------------------------------------------------------- #
# processes: AsyncJobInfo + start/poll/stop
# --------------------------------------------------------------------------- #

def _job_cfg() -> Config:
    cfg = Config()
    cfg.sandbox = False
    cfg.allow_shell = True
    return cfg


def test_async_job_lifecycle_start_poll_stop(tmp_path):
    info = processes.start_async_job(
        tmp_path,
        [sys.executable, "-u", "-c",
         "import time; print('hi async'); time.sleep(30)"],
        cfg=_job_cfg())
    assert info.job_id.startswith("job_")
    assert info.status == "running" and info.pid > 0
    deadline = time.time() + 3
    tail = ""
    while time.time() < deadline:
        tail = processes.poll_async_job(tmp_path, info.job_id).log_tail
        if "hi async" in tail:
            break
        time.sleep(0.05)
    assert "hi async" in tail
    stopped = processes.stop_async_job(tmp_path, info.job_id)
    assert stopped.status == "stopped"


def test_async_job_duplicate_running_command_is_reused_not_respawned(tmp_path):
    """A second identical start while the first is still running reuses the
    live job instead of detaching a duplicate process."""
    argv = [sys.executable, "-c", "import time; time.sleep(30)"]
    cfg = _job_cfg()
    first = processes.start_async_job(tmp_path, argv, cfg=cfg)
    try:
        second = processes.start_async_job(tmp_path, argv, cfg=cfg)
        assert second.job_id == first.job_id
        assert second.pid == first.pid
        records = [
            json.loads(path.read_text(encoding="utf-8"))
            for path in sorted(processes._async_dir(tmp_path).glob("*.json"))
        ]
        running = [rec for rec in records if rec.get("status") == "running"]
        assert len(running) == 1, records
        assert running[0]["job_id"] == first.job_id
        stopped = processes.stop_async_job(tmp_path, first.job_id)
        assert stopped.status == "stopped"
        # Positive control: once stopped, the same command may start fresh.
        third = processes.start_async_job(tmp_path, argv, cfg=cfg)
        try:
            assert third.job_id != first.job_id
        finally:
            processes.stop_async_job(tmp_path, third.job_id)
    finally:
        processes.stop_async_job(tmp_path, first.job_id)


def test_auto_background_duplicate_running_command_reuses_existing_job(
        tmp_path):
    """run_with_auto_background never detaches a duplicate of an identical
    running command; it reuses the live job, then allows a new one after stop."""
    argv = [sys.executable, "-c",
            "import time; print('dup-bg', flush=True); time.sleep(30)"]
    command_text = "sleep-dup-background-command"
    first = processes.run_with_auto_background(
        tmp_path, argv, timeout_s=30, threshold_s=0.2,
        command_text=command_text)
    assert first["promoted"] is True, first
    try:
        second = processes.run_with_auto_background(
            tmp_path, argv, timeout_s=30, threshold_s=0.2,
            command_text=command_text)
        assert second["promoted"] is True, second
        assert second["job_id"] == first["job_id"]
        assert second.get("deduplicated") is True
        records = [
            json.loads(path.read_text(encoding="utf-8"))
            for path in sorted(processes._async_dir(tmp_path).glob("*.json"))
        ]
        running = [rec for rec in records if rec.get("status") == "running"]
        assert len(running) == 1, records
        assert running[0]["job_id"] == first["job_id"]
        processes.stop_async_job(tmp_path, first["job_id"])
        # Positive control: after the existing job stops, a fresh one starts.
        third = processes.run_with_auto_background(
            tmp_path, argv, timeout_s=30, threshold_s=0.2,
            command_text=command_text)
        try:
            assert third["promoted"] is True, third
            assert third["job_id"] != first["job_id"]
        finally:
            processes.stop_async_job(tmp_path, third["job_id"])
    finally:
        processes.stop_async_job(tmp_path, first["job_id"])


def test_async_job_log_tail_is_redacted(tmp_path):
    info = processes.start_async_job(
        tmp_path,
        [sys.executable, "-c",
         "print('sk-abcdefghijklmnopqrstuvwxyz123456')"],
        cfg=_job_cfg())
    deadline = time.time() + 5
    polled = None
    while time.time() < deadline:
        polled = processes.poll_async_job(tmp_path, info.job_id)
        if polled.status == "exited":
            break
        time.sleep(0.05)
    assert polled is not None
    assert "sk-abcdefghijklmnopqrstuvwxyz123456" not in polled.log_tail
    assert "[REDACTED]" in polled.log_tail


def test_async_job_unknown_id_is_reported(tmp_path):
    info = processes.poll_async_job(tmp_path, "job_nope")
    assert info.status == "unknown"
    stopped = processes.stop_async_job(tmp_path, "job_nope")
    assert stopped.status == "unknown"


def test_async_job_registered_for_session_cancellation(tmp_path):
    from pedacito.session_ctx import SessionContext, use_session
    sess = SessionContext(root=tmp_path, cfg=_job_cfg())
    with use_session(sess):
        info = processes.start_async_job(
            tmp_path,
            [sys.executable, "-c", "import time; time.sleep(30)"],
            cfg=_job_cfg())
    assert any(r["kind"] == "subprocess"
               for r in sess.resource_registry.list_resources())
    sess.cancel()
    polled = processes.poll_async_job(tmp_path, info.job_id)
    assert polled.status in ("exited", "stopped", "stop_incomplete")


# --------------------------------------------------------------------------- #
# tools: tool_run optional async parameters
# --------------------------------------------------------------------------- #

class _FakeIndex:
    root: Path


def test_tool_run_background_start_status_stop(tmp_path):
    from pedacito import tools
    index = _FakeIndex()
    index.root = tmp_path
    cfg = _job_cfg()
    cfg.allow_shell = True
    out = tools.tool_run(
        index, cfg,
        f"{sys.executable} -c \"import time; time.sleep(30)\"",
        job_action="start")
    assert "async job" in out and "running" in out
    job_id = out.split()[2] if "async job" in out else ""
    # status
    status = tools.tool_run(index, cfg, "", job_id=job_id, job_action="status")
    assert "async job" in status
    # stop
    stopped = tools.tool_run(index, cfg, "", job_id=job_id, job_action="stop")
    assert "stopped" in stopped


def test_tool_run_background_needs_a_command(tmp_path):
    from pedacito import tools
    index = _FakeIndex()
    index.root = tmp_path
    cfg = _job_cfg()
    cfg.allow_shell = True
    out = tools.tool_run(index, cfg, "   ", job_action="start")
    assert out.startswith("ERROR")


# --------------------------------------------------------------------------- #
# GUI /api/agents backend routes
# --------------------------------------------------------------------------- #

def test_agents_list_is_empty_offline(monkeypatch):
    from pedacito.gui import server as gui_server
    # No daemon running: `_daemon_sessions` must return [] and never raise.
    monkeypatch.setattr(daemon, "daemon_request",
                        lambda *a, **k: (0, {"error": "daemon not running"}))
    assert gui_server._daemon_sessions() == []
    status, body = gui_server._agents_list({}, None)
    assert status == 200 and body == {"ok": True, "agents": []}


def test_agents_route_dispatches_actions(monkeypatch):
    from pedacito.gui import server as gui_server
    calls: list = []

    def fake_request(method, path, body=None, timeout=3.0):
        calls.append((method, path, body))
        if method == "GET" and path == "/v1/sessions":
            return 200, {"sessions": [{"session_id": "ses_x"}]}
        return 200, {"ok": True, "session_id": "ses_x"}

    monkeypatch.setattr(daemon, "daemon_request", fake_request)
    status, body = gui_server._agents_route("GET", "/api/agents", {}, None)
    assert status == 200 and body["agents"] == [{"session_id": "ses_x"}]
    status, body = gui_server._agents_route(
        "POST", "/api/agents/ses_x/steer", {}, {"message": "hi"})
    assert status == 200 and body["ok"] is True
    status, body = gui_server._agents_route(
        "POST", "/api/agents/ses_x/cancel", {}, {})
    assert status == 200
    status, body = gui_server._agents_route(
        "POST", "/api/agents/ses_x/attach", {}, {})
    assert status == 200
    status, body = gui_server._agents_route(
        "GET", "/api/agents/ses_x/diff", {}, None)
    assert status == 200
    # unknown action -> 404
    status, _ = gui_server._agents_route(
        "POST", "/api/agents/ses_x/bogus", {}, {})
    assert status == 404


def test_agents_route_offline_attach_returns_503(monkeypatch):
    from pedacito.gui import server as gui_server
    monkeypatch.setattr(daemon, "daemon_request",
                        lambda *a, **k: (0, {"error": "daemon not running"}))
    status, body = gui_server._agents_route(
        "POST", "/api/agents/ses_x/attach", {}, {})
    assert status == 503 and body["ok"] is False


# --------------------------------------------------------------------------- #
# CLI: pdc agents / pdc sessions
# --------------------------------------------------------------------------- #

def test_agents_list_offline_exits_cleanly(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(daemon, "read_daemon_info", lambda *a, **k: None)
    code = cli.main(["agents", "list", "--json"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload == {"sessions": []}


def test_sessions_alias_lists_offline(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(daemon, "read_daemon_info", lambda *a, **k: None)
    code = cli.main(["sessions"])
    assert code == 0
    assert "daemon not running" in capsys.readouterr().out


def test_agents_list_shows_sessions(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(daemon, "read_daemon_info",
                        lambda *a, **k: {"pid": 1, "url": "http://127.0.0.1:1",
                                         "token": "t"})
    monkeypatch.setattr(daemon, "daemon_request", lambda *a, **k: (
        200, {"sessions": [{"session_id": "ses_x", "state": "running",
                            "root": str(tmp_path), "worktree_branch": "",
                            "task": "do work"}]}))
    code = cli.main(["agents", "list"])
    assert code == 0
    out = capsys.readouterr().out
    assert "ses_x" in out and "running" in out


def test_background_flag_is_parsed():
    parser = cli.build_parser()
    args = parser.parse_args(["ask", ".", "-t", "hello", "--background",
                              "--worktree-branch", "refactor", "--no-worktree"])
    assert args.background is True
    assert args.worktree_branch == "refactor"
    assert args.no_worktree is True
    assert args.task == "hello"


def test_agents_attach_prints_a_status_summary(tmp_path, monkeypatch, capsys):
    meta = {"ok": True, "attached": True, "session_id": "ses_x",
            "state": "running", "task": "do work",
            "worktree_branch": "pedacito/ask-x", "root": str(tmp_path),
            "progress": {"phase": "running", "step": 2, "max_steps": 0},
            "tokens": {"prompt": 10, "completion": 5, "total": 15},
            "cost_usd": 0.0012, "changed_files": ["README.md"], "error": ""}
    monkeypatch.setattr(daemon, "read_daemon_info",
                        lambda *a, **k: {"pid": 1, "url": "http://127.0.0.1:1",
                                         "token": "t"})
    monkeypatch.setattr(daemon, "daemon_request", lambda *a, **k: (200, meta))
    code = cli.main(["agents", "attach", "ses_x"])
    assert code == 0
    out = capsys.readouterr().out
    assert "ses_x" in out and "running" in out and "do work" in out
    assert "pedacito/ask-x" in out and "README.md" in out


def test_daemon_stop_returns_ok_true_on_acknowledged_stop(tmp_path, monkeypatch,
                                                          capsys):
    state = tmp_path / "state"
    info = {"pid": 1, "url": "http://127.0.0.1:1", "token": "t"}
    # The daemon acknowledges the stop but the discovery file never disappears:
    # the JSON `ok` must still read True on a successful stop request.
    monkeypatch.setattr(daemon, "read_daemon_info", lambda *a, **k: info)
    monkeypatch.setattr(daemon, "daemon_request",
                        lambda *a, **k: (202, {"ok": True, "stopping": True}))
    clock = {"t": 100.0}
    monkeypatch.setattr(cli.time, "time", lambda: clock["t"])
    monkeypatch.setattr(cli.time, "sleep",
                        lambda s: clock.__setitem__("t", clock["t"] + s))
    code = cli.main(["daemon", "stop", "--json", "--state-dir", str(state)])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["running"] is True
