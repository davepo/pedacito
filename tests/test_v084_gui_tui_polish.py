"""v0.8.4 GUI/TUI polish (WP-8411).

Hermetic checks for: headless stdin commands piped while a prompt waits
(TUI-01), visible stall status for silent GUI jobs (GUI-01), `latest` trace
resolution (GUI-02), the seamless-preset 2x2 tile preview (GUI-03) and the
campaign Run button plus the takeover hand-off into the Task composer.
"""
from __future__ import annotations

import io
import json
import re
import sys
import threading
import time
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import events  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.gui import core, jobs, server  # noqa: E402
from pedacito.tui import TuiSession  # noqa: E402

STATIC = Path(__file__).resolve().parents[1] / "pedacito" / "gui" / "static"
LOCALES = Path(__file__).resolve().parents[1] / "pedacito" / "locales"


# ----------------------------------------------------------------- TUI-01 ---

def test_headless_slash_command_piped_during_a_prompt_is_queued_not_dropped(tmp_path):
    # `with` restores the process-global permission broker the session
    # installs; leaking it would flip later tests in the same worker.
    with TuiSession(tmp_path, Config(), headless=True,
                    stdin=io.StringIO("/checkpoints\n/tree\ny\n"),
                    stdout=io.StringIO()) as session:
        assert session._read_answer_line() == "y"
        assert session._headless_pending == ["/checkpoints", "/tree"]


def test_headless_prompt_answer_at_eof_is_empty_and_commands_still_queue(tmp_path):
    with TuiSession(tmp_path, Config(), headless=True,
                    stdin=io.StringIO("/a11y status\n"),
                    stdout=io.StringIO()) as session:
        assert session._read_answer_line() is None
        assert session._headless_pending == ["/a11y status"]


def test_queued_headless_commands_run_in_order_after_the_task(tmp_path):
    out = io.StringIO()
    with TuiSession(tmp_path, Config(), headless=True,
                    stdin=io.StringIO("/quit\n"), stdout=out) as session:
        session._headless_pending.extend(["/keys", "/help"])
        assert session._run_headless() == 0
        text = out.getvalue()
        assert "Pedacito TUI commands" in text       # /help ran
        assert session._headless_pending == []


def test_quit_in_the_queue_keeps_later_commands_visible_not_silent(tmp_path):
    out = io.StringIO()
    with TuiSession(tmp_path, Config(), headless=True,
                    stdin=io.StringIO(""), stdout=out) as session:
        session._headless_pending.extend(["/quit", "/help"])
        session._run_headless()
        text = out.getvalue()
        assert "Pedacito TUI commands" not in text
        assert "not run (session ended before it could start): /help" in text


def test_headless_run_restores_previous_permission_broker_and_close_is_idempotent(
        tmp_path):
    from pedacito import security

    previous = security.permission_handler()
    sentinel = lambda info: (True, "allowed")  # noqa: E731
    security.install_permission_hook(sentinel)
    try:
        session = TuiSession(tmp_path, Config(), headless=True,
                             stdin=io.StringIO("/quit\n"),
                             stdout=io.StringIO())
        assert security.permission_handler() == session._permission_hook
        assert session.run() == 0
        assert security.permission_handler() is sentinel
        # A second close must not clobber the restored broker.
        session.close()
        assert security.permission_handler() is sentinel
    finally:
        security.install_permission_hook(previous)


# ----------------------------------------------------------------- GUI-01 ---

def test_stall_status_flags_a_silent_job_and_clears_when_tokens_flow():
    now = time.time()
    job = core.Job(1, "new", "build")
    job.started = now - 120
    text = jobs.stall_status(job, {"model": "Inkling-2-Mini"}, now)
    assert text.startswith("waiting on model / uncalibrated profile")
    assert "Inkling-2-Mini" in text and "no tokens for" in text

    job.live_tokens = 7
    assert jobs.stall_status(job, {}, now) == ""

    job.live_tokens = 0
    job.live_updated = now - 1
    assert jobs.stall_status(job, {}, now) == ""

    job.live_updated = now - 120
    job.active = False
    assert jobs.stall_status(job, {}, now) == ""


def test_watch_stall_publishes_the_note_and_clears_it_when_the_job_ends(monkeypatch):
    monkeypatch.setattr(jobs, "_STALL_POLL_S", 0.01)
    monkeypatch.setattr(jobs, "STALL_NOTE_AFTER_S", 0.0)
    job = core.Job(2, "task", "t")
    messages: list[str] = []
    published: list[str] = []
    state = types.SimpleNamespace(
        lock=threading.RLock(), llm_call={"model": "m"}, note="",
        bus=types.SimpleNamespace(publish=lambda kind, **kw: published.append(kind)),
        add_message=lambda role, text="", **extra: messages.append(text))
    watcher = threading.Thread(target=jobs._watch_stall, args=(job, state))
    watcher.start()
    deadline = time.time() + 5
    while not messages and time.time() < deadline:
        time.sleep(0.01)
    assert state.note.startswith("waiting on model")
    assert published and set(published) == {"status"}
    job.active = False
    watcher.join(5)
    assert not watcher.is_alive()
    assert state.note == ""


# ----------------------------------------------------------------- GUI-02 ---

def _write_run(root: Path, session_id: str, name: str) -> None:
    d = root / ".pedacito" / events.EVENT_DIR
    d.mkdir(parents=True, exist_ok=True)
    recs = [
        {"t": 1000.0, "kind": "step", "session_id": session_id, "seq": 1,
         "action": "read", "file": "a.py"},
        {"t": 1001.0, "kind": "call", "session_id": session_id, "seq": 2,
         "prompt_tokens": 100, "completion_tokens": 20, "model": "m",
         "provider": "p", "seconds": 0.5},
        {"t": 1002.0, "kind": "exit", "session_id": session_id, "seq": 3,
         "code": 0},
    ]
    (d / name).write_text("".join(json.dumps(r) + "\n" for r in recs),
                          encoding="utf-8")


def test_trace_latest_resolves_to_the_newest_real_run(tmp_path, monkeypatch):
    _write_run(tmp_path, "gui-default", "20260101-000000-1.jsonl")
    state = types.SimpleNamespace(root=tmp_path, session_id="gui-default",
                                  lock=threading.RLock())
    monkeypatch.setattr(server, "STATE", state)
    for q in ({"run": ["latest"]}, {"run": ["last"]}, {}):
        status, payload = server._trace(q)
        assert status == 200 and payload["ok"] is True
        trace = payload["trace"]
        assert trace["run_id"] == "gui-default"
        assert trace["started_at"] > 0
        assert trace["spans"]


def test_trace_latest_prefers_this_session_then_any_session(tmp_path, monkeypatch):
    _write_run(tmp_path, "other-session", "20260102-000000-1.jsonl")
    _write_run(tmp_path, "mine", "20260101-000000-1.jsonl")
    state = types.SimpleNamespace(root=tmp_path, session_id="mine",
                                  lock=threading.RLock())
    monkeypatch.setattr(server, "STATE", state)
    assert server._trace({"run": ["latest"]})[1]["trace"]["run_id"] == "mine"
    state.session_id = "unknown"
    assert server._trace({"run": ["latest"]})[1]["trace"]["run_id"] == "other-session"


def test_trace_latest_with_zero_runs_falls_back_gracefully(tmp_path, monkeypatch):
    state = types.SimpleNamespace(root=tmp_path, session_id="gui-default",
                                  lock=threading.RLock())
    monkeypatch.setattr(server, "STATE", state)
    status, payload = server._trace({"run": ["latest"]})
    assert status == 200 and payload["ok"] is True
    assert payload["trace"]["spans"] == []


# ----------------------------------------------------------------- GUI-03 ---

def test_seamless_preset_checks_the_2x2_tile_preview():
    app = (STATIC / "app.js").read_text(encoding="utf-8")
    start = app.index("presetSel.addEventListener('change'")
    handler = app[start:app.index("const profSel", start)]
    assert "tileChk.checked = true" in handler
    assert "paintPreview()" in handler
    assert handler.index("tileChk.checked = true") < handler.index("const current")


# ------------------------------------------------- campaign Run & takeover ---

def test_campaign_view_wires_run_and_the_takeover_hand_off():
    view = (STATIC / "views" / "campaign.js").read_text(encoding="utf-8")
    assert "'/api/campaign/run', { id: c.campaign_id }" in view
    assert "'running', 'paused', 'completed'" in view
    assert "setPromptDraft(tt('takeover_prompt'" in view
    assert "setView('chat')" in view
    assert "PDC.openWsTab('campaign')" in view
    assert "banner_resume" in view


def test_takeover_prompt_carries_the_wp_context_keys():
    text = (LOCALES / "en.json").read_text(encoding="utf-8")
    catalog = json.loads(text)
    prompt = catalog["gui.campaign.takeover_prompt"]
    for placeholder in ("{wp}", "{id}", "{files}", "{worktree}", "{checkpoint}"):
        assert placeholder in prompt
    assert "Resume Campaign" in prompt


def test_new_campaign_labels_exist_in_every_locale():
    keys = ("gui.campaign.act_run", "gui.campaign.done_run",
            "gui.campaign.takeover_prompt")
    for path in sorted(LOCALES.glob("*.json")):
        catalog = json.loads(path.read_text(encoding="utf-8"))
        for key in keys:
            assert catalog.get(key), (path.name, key)
        placeholders = set(re.findall(r"\{\w+\}",
                                      catalog["gui.campaign.takeover_prompt"]))
        assert placeholders == {"{wp}", "{id}", "{files}", "{worktree}",
                                "{checkpoint}"}, path.name
