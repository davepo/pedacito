"""WP-7102: ephemeral /btw side questions, the live /diff pane, and Esc undo.

/btw must stay read-only: it works on a snapshot, never writes the coding
transcript or the SessionStore, and never touches the cached prompt prefix.
"""
from __future__ import annotations

import copy
import io
import shutil
import subprocess
import threading
from types import SimpleNamespace

import pytest

from pedacito import btw as btw_mod
from pedacito import config as config_mod
from pedacito.btw import BtwAnswer, ask_btw, build_btw_messages
from pedacito.gui import core, server
from pedacito.tui import TuiSession


class FakeBtwClient:
    """Records every request; answers without a network."""

    def __init__(self, reply="It is 42.", error=None):
        self.reply = reply
        self.error = error
        self.calls: list[list[dict]] = []

    def chat(self, messages, max_tokens, **kwargs):
        self.calls.append(copy.deepcopy(messages))
        if self.error is not None:
            raise self.error
        return self.reply

    def timing_record(self):
        return SimpleNamespace(prompt_tokens=11, completion_tokens=3)


def _session(tmp_path, client=None, width=120, height=30):
    return TuiSession(tmp_path, config_mod.Config(), client=client,
                      headless=True, stdout=io.StringIO(),
                      width=width, height=height)


def _snapshot():
    return [
        {"role": "user", "content": "refactor the parser"},
        {"role": "assistant", "content": "I will split tokenize()."},
        {"role": "tool", "content": "raw tool output"},
        {"role": "user", "content": "   "},
    ]


# --- build_btw_messages: read-only and standalone ----------------------------

def test_build_btw_messages_never_mutates_the_snapshot():
    snapshot = _snapshot()
    before = copy.deepcopy(snapshot)
    msgs = build_btw_messages("why split it?", transcript_snapshot=snapshot,
                              project_summary="pedacito core")
    assert snapshot == before
    msgs[1]["content"] = "edited"
    assert snapshot == before


def test_build_btw_messages_is_standalone_and_keeps_only_chat_roles():
    msgs = build_btw_messages("what time is it?",
                              transcript_snapshot=_snapshot())
    assert [m["role"] for m in msgs] == ["system", "user"]
    body = msgs[1]["content"]
    assert "Side question:\nwhat time is it?" in body
    assert "raw tool output" not in body
    assert "user: refactor the parser" in body


def test_build_btw_messages_respects_the_context_budget():
    snapshot = [{"role": "user", "content": "x" * 5000} for _ in range(10)]
    msgs = build_btw_messages("q", transcript_snapshot=snapshot,
                              max_context_chars=1200)
    assert len(msgs[1]["content"]) < 1400


def test_build_btw_messages_handles_non_mapping_rows_and_empty_input():
    msgs = build_btw_messages("", transcript_snapshot=["junk", None])
    assert msgs[-1]["role"] == "user"
    assert "Side question:" in msgs[-1]["content"]


# --- ask_btw: tool-free, redacted, KV-cache neutral ---------------------------

def test_ask_btw_returns_a_redacted_answer_and_token_counts():
    client = FakeBtwClient(
        reply="Use key sk-abcdefghijklmnopqrstuvwxyz123456 for that.")
    snapshot = _snapshot()
    before = copy.deepcopy(snapshot)
    ans = ask_btw(None, config_mod.Config(), "which key?",
                  transcript_snapshot=snapshot, client=client)
    assert isinstance(ans, BtwAnswer)
    assert ans.ok is True
    assert "sk-abcdefghijklmnopqrstuvwxyz123456" not in ans.answer
    assert "[REDACTED]" in ans.answer
    assert (ans.prompt_tokens, ans.completion_tokens) == (11, 3)
    assert snapshot == before


def test_ask_btw_sends_only_the_standalone_btw_messages():
    client = FakeBtwClient()
    ask_btw(None, config_mod.Config(), "ping", transcript_snapshot=_snapshot(),
            client=client)
    assert len(client.calls) == 1
    sent = client.calls[0]
    assert sent[0]["role"] == "system"
    assert sent[0]["content"] == btw_mod.build_btw_messages(
        "ping", transcript_snapshot=_snapshot())[0]["content"]


def test_ask_btw_does_not_mutate_the_callers_message_prefix():
    prefix = [{"role": "system", "content": "CODING SYSTEM"},
              {"role": "user", "content": "task"}]
    before = copy.deepcopy(prefix)
    ask_btw(None, config_mod.Config(), "side", transcript_snapshot=prefix,
            client=FakeBtwClient())
    assert prefix == before


def test_ask_btw_reports_errors_without_raising():
    client = FakeBtwClient(error=RuntimeError(
        "upstream said api_key = 'Zx9Qw3Lp7Rt2Yu8Io5Pa'"))
    ans = ask_btw(None, config_mod.Config(), "q", client=client)
    assert ans.ok is False
    assert ans.answer == ""
    assert "Zx9Qw3Lp7Rt2Yu8Io5Pa" not in ans.error


def test_ask_btw_refuses_an_empty_question_without_calling_the_model():
    client = FakeBtwClient()
    ans = ask_btw(None, config_mod.Config(), "   ", client=client)
    assert ans.ok is False and client.calls == []


# --- TUI /btw overlay ----------------------------------------------------------

def test_tui_btw_answers_in_the_overlay_without_touching_the_transcript(tmp_path):
    session = _session(tmp_path, FakeBtwClient())
    try:
        rows_before = list(session.transcript)
        session.handle_line("/btw what is 6 times 7?")
        assert session.btw_open is True
        assert session.btw_busy is False
        assert session.btw_answer == "It is 42."
        assert session.btw_question == "what is 6 times 7?"
        assert session.transcript == rows_before
        assert "/btw" in session.render_frame(120, 30)
        assert "It is 42." in session.render_frame(120, 30)
    finally:
        session.close()


def test_tui_btw_esc_dismisses_and_clear_resets(tmp_path):
    session = _session(tmp_path, FakeBtwClient())
    try:
        session.handle_line("/btw ping")
        session.handle_key("ESC")
        assert session.btw_open is False
        assert "It is 42." not in session.render_frame(120, 30)
        session.handle_line("/btw")
        assert session.btw_open is True
        session.handle_line("/btw clear")
        assert session.btw_open is False
        assert session.btw_question == "" and session.btw_answer == ""
    finally:
        session.close()


def test_tui_btw_unread_badge_when_answer_lands_while_closed(tmp_path):
    session = _session(tmp_path, FakeBtwClient())
    try:
        session.btw_open = False
        session.btw_question = "later?"
        session._run_btw(session._btw_seq, "later?", [])
        assert session.btw_unread is True
        assert "[btw \u2022]" in session.render_frame(120, 30)
        session.handle_line("/btw")
        assert session.btw_open is True
        assert session.btw_unread is False
        assert "[btw \u2022]" not in session.render_frame(120, 30)
    finally:
        session.close()


def test_tui_btw_stale_answer_is_dropped_after_clear(tmp_path):
    session = _session(tmp_path, FakeBtwClient())
    try:
        seq = session._btw_seq
        session.handle_line("/btw clear")
        session._run_btw(seq, "old", [])
        assert session.btw_answer == "" and session.btw_unread is False
    finally:
        session.close()


def test_tui_btw_failure_is_shown_not_raised(tmp_path):
    session = _session(tmp_path, FakeBtwClient(error=RuntimeError("offline")))
    try:
        session.handle_line("/btw ping")
        assert session.btw_answer.startswith("error: ")
        assert "offline" in session.btw_answer
    finally:
        session.close()


# --- TUI /diff pane --------------------------------------------------------------

def _git(cwd, *args):
    subprocess.run(["git", "-c", "user.email=t@example.com",
                    "-c", "user.name=t", *args], cwd=str(cwd), check=True,
                   capture_output=True, timeout=30)


needs_git = pytest.mark.skipif(shutil.which("git") is None,
                               reason="git not on PATH")


@needs_git
def test_diff_pane_refreshes_live_as_edits_land(tmp_path):
    _git(tmp_path, "init", "-q")
    target = tmp_path / "a.txt"
    target.write_text("one\n", encoding="utf-8")
    _git(tmp_path, "add", "a.txt")
    _git(tmp_path, "commit", "-q", "-m", "init")
    session = _session(tmp_path)
    try:
        target.write_text("two\n", encoding="utf-8")
        session.handle_line("/diff pane")
        assert session.diff_pane_open is True
        assert any(line == "+two" for line in session.diff_pane_lines)
        assert "/diff live" in session.render_frame(120, 30)

        target.write_text("three\n", encoding="utf-8")
        session.diff_pane_stamp = 0.0
        session._idle_tick()
        assert any(line == "+three" for line in session.diff_pane_lines)
        assert not any(line == "+two" for line in session.diff_pane_lines)

        session.handle_line("/diff off")
        assert session.diff_pane_open is False
        assert "/diff live" not in session.render_frame(120, 30)
    finally:
        session.close()


def test_diff_pane_narrow_width_shows_a_note_without_crashing(tmp_path):
    session = _session(tmp_path, width=80, height=30)
    try:
        session.handle_line("/diff live")
        frame = session.render_frame(80, 30)
        assert "needs width >= 100" in frame
        assert len(frame.splitlines()) == 30
    finally:
        session.close()


def test_diff_pane_outside_git_falls_back_to_snapshot_diff(tmp_path):
    session = _session(tmp_path)
    try:
        session.refresh_diff_pane()
        assert session.diff_pane_lines == []
        session.handle_line("/diff pane")
        assert session.diff_pane_lines
        assert "No git repository or snapshot" in session.diff_pane_lines[0]
    finally:
        session.close()


def test_diff_refresh_is_a_noop_while_the_pane_is_closed(tmp_path, monkeypatch):
    session = _session(tmp_path)
    try:
        called = []
        monkeypatch.setattr(session, "_git_diff_text",
                            lambda: called.append(1) or "")
        session.refresh_diff_pane()
        assert called == []
    finally:
        session.close()


def test_bare_diff_keeps_its_text_behaviour(tmp_path):
    session = _session(tmp_path)
    try:
        session.handle_line("/diff")
        assert session.diff_pane_open is False
        assert any("No git changes" in text for _kind, text in session.transcript)
    finally:
        session.close()


# --- Esc precedence and message undo ---------------------------------------------

def test_esc_closes_picker_then_btw_then_restores_last_message(tmp_path):
    session = _session(tmp_path, FakeBtwClient())
    try:
        session.handle_line("/btw ping")
        session.picker_open = True
        session.picker_items = [{"kind": "file", "value": "a.py",
                                 "label": "a.py", "insert": "@a.py"}]
        session.handle_key("ESC")
        assert session.picker_open is False
        assert session.btw_open is True
        session.handle_key("ESC")
        assert session.btw_open is False

        session.input_buf = "/keys"
        session._submit_input()
        assert session.input_buf == ""
        assert session._last_sent_input == "/keys"
        session.handle_key("ESC")
        assert session.input_buf == "/keys"
        assert session.cursor_pos == len("/keys")
        assert session._last_sent_input == ""
    finally:
        session.close()


def test_esc_keeps_a_typed_buffer_and_scrolls_before_restoring(tmp_path):
    session = _session(tmp_path)
    try:
        session.input_buf = "/keys"
        session._submit_input()
        session.input_buf = "half typed"
        session.handle_key("ESC")
        assert session.input_buf == "half typed"
        assert session._last_sent_input == "/keys"

        session.input_buf = ""
        session.scroll_offset = 5
        session.handle_key("ESC")
        assert session.scroll_offset == 0
        assert session.input_buf == ""

        session.handle_key("ESC")
        assert session.input_buf == "/keys"
    finally:
        session.close()


def test_esc_closes_the_session_switcher_before_editing(tmp_path):
    session = _session(tmp_path)
    try:
        session._switcher_open = True
        session.handle_key("ESC")
        assert session._switcher_open is False
    finally:
        session.close()


# --- GUI POST /api/btw --------------------------------------------------------------

@pytest.fixture
def gui_state(tmp_path, monkeypatch):
    monkeypatch.setattr(core.STATE, "root", tmp_path)
    monkeypatch.setattr(core.STATE, "cfg", config_mod.Config())
    thread = [
        {"id": 1, "role": "user", "text": "fix the bug"},
        {"id": 2, "role": "assistant", "text": "patched app.py"},
    ]
    monkeypatch.setattr(core.STATE, "messages", thread)
    return thread


def _post_btw(question):
    return server.POST_ROUTES["/api/btw"]({}, {"question": question})


def test_gui_btw_rejects_an_empty_question(gui_state):
    code, obj = _post_btw("  ")
    assert code == 400 and obj["ok"] is False


def test_gui_btw_passes_a_read_only_snapshot_and_leaves_the_thread(
        gui_state, monkeypatch):
    before = copy.deepcopy(gui_state)
    seen = {}

    def fake_ask(root, cfg, question, *, transcript_snapshot=(), **_kw):
        seen["snapshot"] = list(transcript_snapshot)
        seen["lock_free"] = []

        def probe():
            got = core.STATE.lock.acquire(timeout=2)
            if got:
                core.STATE.lock.release()
            seen["lock_free"].append(got)

        worker = threading.Thread(target=probe)
        worker.start()
        worker.join(5)
        return BtwAnswer(ok=True, question=question, answer="done",
                         model="m", elapsed_s=0.1)

    monkeypatch.setattr(btw_mod, "ask_btw", fake_ask)
    code, obj = _post_btw("what changed?")
    assert code == 200
    assert obj == {"ok": True, "question": "what changed?", "answer": "done",
                   "model": "m", "elapsed_s": 0.1, "error": ""}
    assert seen["lock_free"] == [True]
    assert seen["snapshot"] == [
        {"role": "user", "content": "fix the bug"},
        {"role": "assistant", "content": "patched app.py"},
    ]
    assert gui_state == before
    assert core.STATE.messages == before


def test_gui_btw_failure_is_reported_in_the_payload(gui_state, monkeypatch):
    monkeypatch.setattr(
        btw_mod, "ask_btw",
        lambda *a, **k: BtwAnswer(ok=False, question="q", answer="",
                                  model="m", error="no model"))
    code, obj = _post_btw("q")
    assert code == 200
    assert obj["ok"] is False and obj["error"] == "no model"
    assert len(core.STATE.messages) == 2


def test_gui_btw_route_is_registered_as_a_post():
    assert "/api/btw" in server.POST_ROUTES
    assert "/api/btw" not in server.GET_ROUTES
