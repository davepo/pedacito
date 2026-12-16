"""WP-5308: keep the GUI responsive during long Auto runs.

The status poll gets a `?lite=1` mode (no transcript, capped live buffers),
the full `/api/state` shape stays unchanged, and the page carries the
coalescing guards that stop SSE bursts from freezing the window."""

from __future__ import annotations

from pathlib import Path

import pytest

from pedacito import config as config_mod
from pedacito.gui import core

# `gui` below is test_gui's server fixture: pytest hands it to each test as a
# parameter, which ruff otherwise reads as a redefinition.
# ruff: noqa: F811
from test_gui import gui  # noqa: F401  (the shared server fixture)

STATIC = Path(__file__).resolve().parent.parent / "pedacito" / "gui" / "static"
LITE_CAP = 32_768


def _read(rel: str) -> str:
    return (STATIC / rel).read_text(encoding="utf-8")


def _seed_transcript():
    core.STATE.add_message("user", "first question")
    core.STATE.add_message("assistant", "first answer")


def test_full_state_keeps_messages_and_shape(gui):
    _seed_transcript()
    status, body = gui.get("/api/state")
    assert status == 200
    assert [m["text"] for m in body["messages"]] == [
        "first question", "first answer"]
    for key in ("messages", "plan", "job", "profile", "recent", "model",
                "usage", "calibration", "needs_setup", "threads"):
        assert key in body
    assert "messages_count" not in body


def test_lite_state_omits_messages_and_reports_count(gui):
    _seed_transcript()
    status, body = gui.get("/api/state?lite=1")
    assert status == 200
    assert "messages" not in body
    assert body["messages_count"] == 2
    assert "plan" in body and "profile" in body and "usage" in body


@pytest.mark.parametrize("flag", ["0", "false", ""])
def test_non_truthy_lite_flag_keeps_full_payload(gui, flag):
    _seed_transcript()
    status, body = gui.get(f"/api/state?lite={flag}")
    assert status == 200
    assert len(body["messages"]) == 2


def test_lite_state_caps_live_buffers_and_full_state_does_not(gui):
    reasoning = "r" * 100_000 + "REASON-TAIL"
    content = "c" * 50_000 + "CONTENT-TAIL"
    with core.STATE.lock:
        job = core.Job(4242, "task", "streaming")
        job.live_reasoning = reasoning
        job.live_content = content
        core.STATE.job = job
    try:
        _s, lite = gui.get("/api/state?lite=1")
        lj = lite["job"]
        assert len(lj["live_reasoning"]) <= LITE_CAP
        assert len(lj["live_content"]) <= LITE_CAP
        assert lj["live_reasoning"].endswith("REASON-TAIL")
        assert lj["live_content"].endswith("CONTENT-TAIL")

        _s, full = gui.get("/api/state")
        assert full["job"]["live_reasoning"] == reasoning
        assert full["job"]["live_content"] == content
    finally:
        with core.STATE.lock:
            core.STATE.job = None


def test_status_lite_keyword_is_optional(gui):
    with core.STATE.lock:
        core.STATE.cfg = config_mod.Config()
    payload = core.STATE.status()
    assert "messages" not in payload
    assert "job" in payload and payload["job"] is None
    assert core.STATE.status(lite=True)["job"] is None


def test_messages_count_tracks_transcript(gui):
    assert core.STATE.messages_count() == 0
    _seed_transcript()
    assert core.STATE.messages_count() == 2


def test_app_polls_are_guarded_and_coalesced():
    app = _read("app.js")
    assert "let refreshInFlight = null, refreshPending = false" in app
    assert "if (refreshInFlight) { refreshPending = true; return refreshInFlight; }" in app
    assert "'/api/state?lite=1'" in app
    assert "refreshState({ full: true })" in app


def test_emit_is_coalesced_per_frame():
    app = _read("app.js")
    start = app.index("function emit()")
    body = app[start:start + 400]
    assert "requestAnimationFrame(flush)" in body
    assert "setTimeout(flush, 16)" in body
    assert "emitQueued" in body


def test_live_buffers_capped_on_stream_delta():
    app = _read("app.js") + "\n" + _read("views/workspace.js")
    assert "const MAX_LIVE_DISPLAY = 32768;" in app
    assert "delta_reasoning).slice(-MAX_LIVE_DISPLAY)" in app
    assert "delta_content).slice(-MAX_LIVE_DISPLAY)" in app


def test_live_drawer_scroll_is_frame_throttled():
    app = _read("app.js") + "\n" + _read("views/workspace.js")
    assert "const scrollRafRef = useRef(0);" in app
    assert "cancelAnimationFrame(scrollRafRef.current)" in app


def test_terminal_batches_lines_and_caps_replay():
    dialogs = _read("views/dialogs.js")
    assert "this.frag = document.createDocumentFragment();" in dialogs
    assert "this.el.appendChild(this.frag);" in dialogs
    assert "if (text && text.length > 65536) text = text.slice(-65536);" in dialogs


def test_foldmsg_memoizes_line_count():
    chat = _read("views/chat.js")
    assert "useMemo(() => (shownText ? shownText.split('\\n').length : 0), [shownText])" in chat


def test_reload_shortcut_handles_f5_and_ctrl_r():
    app = _read("app.js")
    listener = app.index("document.addEventListener('keydown', (e) => {")
    start = app.index("const reloadKey = e.key === 'F5'", listener)
    body = app[start:start + 900]
    assert "e.key === 'F5'" in body
    assert "(e.ctrlKey || e.metaKey) && !e.shiftKey && !e.altKey" in body
    assert "e.preventDefault();" in body
    assert "window.location.reload();" in body


def test_foldmsg_scroll_is_frame_throttled():
    chat = _read("views/chat.js")
    start = chat.index("function FoldMsg(props)")
    body = chat[start:start + 1200]
    assert "const scrollRafRef = useRef(0);" in body
    assert "scrollRafRef.current = requestAnimationFrame(() => {" in body
    assert "cancelAnimationFrame(scrollRafRef.current)" in body
