"""Live cross-client control exercises, with no provider calls."""
from __future__ import annotations

import json
import threading
from types import SimpleNamespace

import pytest

from pedacito import control_ui, daemon, journal, steering
from pedacito.cli.cmd_ops import _cmd_agents
from pedacito.edits import Edit, apply_edits_atomic
from pedacito.gui import core, jobs
from test_daemon_prompt_queue import _wait_until
from test_gui import gui  # noqa: F401
from test_prompt_queue import _tui
from test_wp9316_control_steering import _make_session, daemon_server  # noqa: F401


def test_live_controls_across_cli_gui_tui(
        daemon_server, gui, tmp_path, monkeypatch, capsys):  # noqa: F811
    srv, info = daemon_server
    root = tmp_path / "project"
    root.mkdir()
    path = root / "a.txt"
    path.write_text("one\n", encoding="utf-8")
    inferring, next_step = threading.Event(), threading.Event()
    editing, commit = threading.Event(), threading.Event()
    notes, tasks = [], []
    begin = journal.begin_atomic

    def atomic(*args, **kwargs):
        txn = begin(*args, **kwargs)
        editing.set()
        assert commit.wait(8)
        return txn

    def runner(ctx, task, apply, pins):
        tasks.append(task)
        inferring.set()
        assert next_step.wait(8)
        notes.extend(steering.drain(ctx.cfg._steer))
        apply_edits_atomic(root, [Edit("a.txt", "one", "ONE")], cfg=ctx.cfg)
        notes.extend(steering.drain(ctx.cfg._steer))
        assert steering.drain(ctx.cfg._steer) == []
        return {"reply": "done", "checkpoint_id": "cp1"}

    monkeypatch.setattr(journal, "begin_atomic", atomic)
    monkeypatch.setattr(daemon, "read_daemon_info", lambda state_dir=None: info)
    sid = _make_session(info, srv, root, runner=runner)
    ws = srv.get_session(sid)
    endpoint = f"/api/agents/{sid}/control"
    tui = _tui(tmp_path)
    try:
        code, _ = srv._prompt(ws, {"task": "edit"})
        assert code == 202 and inferring.wait(3)
        stale = gui.get(endpoint)[1]["control"]
        capsys.readouterr()
        assert _cmd_agents(SimpleNamespace(
            action="steer", session_id=sid, message="focus", json=True)) == 0
        assert json.loads(capsys.readouterr().out)["status"] == "pending_boundary"
        assert not notes
        next_step.set()
        assert editing.wait(4)
        assert notes == ["focus"]
        assert gui.post(endpoint, control_ui.command(stale, "pause"))[0] == 409
        state = gui.get(endpoint)[1]["control"]
        assert gui.post(endpoint, control_ui.command(state, "pause"))[1][
            "status"] == "pending_boundary"
        assert path.read_text(encoding="utf-8") == "one\n"
        commit.set()
        assert _wait_until(lambda: ws.control.paused)
        assert path.read_text(encoding="utf-8") == "ONE\n"
        tui.input_buf, tui.cursor_pos = "unsent", 3
        tui.handle_line(f"/control attach {sid}")
        assert tui._control_snapshot["paused"]
        tui.handle_line("/control revise-hunk h1 0 replace one line")
        assert (tui.input_buf, tui.cursor_pos) == ("unsent", 3)
        assert not tasks[1:]
        state = gui.get(endpoint)[1]["control"]
        assert list(state["hunks"]) == ["h1"]
        resume = control_ui.command(state, "resume")
        assert gui.post(endpoint, resume)[1]["status"] == "applied"
        assert gui.post(endpoint, resume)[1]["status"] == "applied"
        assert _wait_until(lambda: not ws.workers)
        assert len(notes) == 2 and "replace one line" in notes[1]
        assert tasks == ["edit"] and ws.checkpoint_id == "cp1"
    finally:
        next_step.set()
        commit.set()
        srv._cancel(ws)
        tui.close()


def test_gui_stop_with_queued_prompt(gui):  # noqa: F811
    running = threading.Event()

    def work(job):
        running.set()
        assert job.cancel_event.wait(5)

    job = jobs.spawn("task", "waiting", work)
    assert running.wait(3)
    state = gui.post("/api/control/snapshot")[1]["control"]
    cmd = control_ui.command(state, "queue-next", "later")
    for _ in range(2):
        assert gui.post("/api/control", cmd)[1]["status"] == "accepted"
    assert gui.post("/api/stop")[1]["ok"]
    assert job.done_event.wait(3)
    state = gui.post("/api/control/snapshot")[1]["control"]
    assert state["fenced"] and state["queued"] == 1
    assert core.STATE.job is job and job.terminal_status == "cancelled"
    assert gui.post("/api/control", control_ui.command(state, "resume"))[0] == 409
    assert core.STATE.pop_next_prompt() is None
    queued, = core.STATE.list_prompt_queue()
    core.STATE.edit_queued_prompt(queued["id"], "explicitly requeued")
    assert core.STATE.pop_next_prompt()["text"] == "explicitly requeued"


def test_daemon_explicit_retry_and_comparison(daemon_server, tmp_path):  # noqa: F811
    srv, info = daemon_server
    calls = []

    def run(ctx, task, apply, pins):
        calls.append((task, apply))
        return {"reply": "done"}

    sid = _make_session(info, srv, tmp_path, runner=run)
    ws = srv.get_session(sid)
    srv._prompt(ws, {"task": "initial", "apply": False})
    assert _wait_until(lambda: not ws.workers)

    def snapshot():
        return srv._control_snapshot(ws)[1]["control"]

    for action, text in (("branch", "topic cp1"), ("update-criteria", "new goal"),
                         ("retry", "smaller steps"), ("compare", "1 2")):
        cmd = control_ui.command(snapshot(), action, text)
        for _ in range(2):
            assert srv._control(ws, cmd)[0] == 200
    assert _wait_until(lambda: not ws.workers)
    state = snapshot()
    assert calls == [("initial", False), ("initial\nRetry strategy: smaller steps", False)]
    assert state["active_branch"] == "topic" and state["checkpoint_id"] == "cp1"
    assert state["criteria_diff"]["added"] == ["new goal"]
    assert state["comparison"]["differences"]["strategy"]["b"] == "smaller steps"


def test_tui_local_control_and_profile_preserve_editor(tmp_path):
    tui = _tui(tmp_path)
    try:
        tui.input_buf, tui.cursor_pos = "draft text", 4
        tui.handle_line("/control pause")
        assert tui._local_snapshot()["paused"]
        tui.handle_line("/control resume")
        tui.handle_line("/control queue-next next")
        assert not tui._local_snapshot()["paused"]
        assert tui._local_snapshot()["queued"] == 1
        tui.cfg.profiles = {"other": {"model": "model2"}}
        tui._profiles("other")
        assert tui.cfg.active_profile == "other"
        assert (tui.input_buf, tui.cursor_pos) == ("draft text", 4)
    finally:
        tui.close()


def test_browser_control_reconnect_preserves_editor(gui):  # noqa: F811
    pw = pytest.importorskip("playwright.sync_api")
    from test_wp9308_layout_tui import _dismiss_overlays, _setup_gui
    _setup_gui(gui)
    assert gui.post("/api/settings/profile", {
        "file": "user", "action": "create", "name": "fast",
        "values": {"base_url": "http://127.0.0.1:1/v1", "model": "fast",
                   "vram_gb": 8, "tier": "small"}})[0] == 200
    with pw.sync_playwright() as p:
        browser = p.chromium.launch()
        try:
            page = browser.new_page()
            page.goto(f"http://127.0.0.1:{gui.port}/", wait_until="domcontentloaded")
            page.wait_for_selector('button[aria-expanded]:has-text("safe step")')
            page.wait_for_function(
                "() => window.PDC && window.PDC.S && window.PDC.S.statusLoaded "
                "&& window.PDC.RT && window.PDC.RT.identityResolved", timeout=10000)
            _dismiss_overlays(page)
            page.fill("#input", "draft text")
            page.eval_on_selector(
                "#input",
                "el => { el.setSelectionRange(2, 6); "
                "el.dispatchEvent(new Event('select', {bubbles: true})); }")
            page.evaluate("""async () => {
              const app = await import('/static/app.js');
              await app.loadSnapshot();
              await app.switchProfile('fast');
            }""")
            page.wait_for_function("window.PDC.S.status.profile === 'fast'")
            assert page.eval_on_selector("#input", """el => [
                document.activeElement === el, el.value, el.selectionStart, el.selectionEnd
            ]""") == [True, "draft text", 2, 6]
        finally:
            browser.close()
