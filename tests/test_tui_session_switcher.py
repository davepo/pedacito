"""WP-5402: the Ctrl+K fuzzy session switcher in the split-screen TUI.

Deterministic: frames go to an in-memory stream and keys are fed through
`handle_key`, so the same tests run on POSIX and Windows CI.
"""
from __future__ import annotations

import io

from pedacito import session_store
from pedacito.config import Config
from pedacito.tui import TuiSession, parse_escape_sequence
from pedacito.tui.session import TUI_DEFAULT_SESSION_ID


def _cfg() -> Config:
    cfg = Config()
    cfg.model = "qwen3-coder"
    cfg.active_profile = "default"
    cfg.context_tokens = 32768
    return cfg


def _session(tmp_path) -> TuiSession:
    return TuiSession(tmp_path, _cfg(), headless=True, width=110, height=30,
                      stdout=io.StringIO())


def _type(session: TuiSession, text: str) -> None:
    for ch in text:
        session.handle_key(ch)


def _ids(session: TuiSession) -> list[str]:
    return [row["session_id"] for row in session._switcher_items]


def test_ctrl_k_opens_and_esc_closes_without_losing_the_draft(tmp_path):
    session = _session(tmp_path)
    try:
        session.input_buf = "half typed prompt"
        session.cursor_pos = 4
        session.handle_key("CTRL_K")
        assert session._switcher_open is True
        saved = session._session_ui_state[TUI_DEFAULT_SESSION_ID]
        assert saved["draft"] == "half typed prompt"
        assert saved["cursor"] == 4

        session.handle_key("ESC")
        assert session._switcher_open is False
        assert session.input_buf == "half typed prompt"
        assert session.cursor_pos == 4
    finally:
        session.close()


def test_ctrl_k_toggles_the_overlay_and_never_kills_the_line(tmp_path):
    session = _session(tmp_path)
    try:
        session.input_buf = "keep this whole line"
        session.cursor_pos = 4
        session.handle_key("CTRL_K")
        assert session._switcher_open is True
        session.handle_key("CTRL_K")
        assert session._switcher_open is False
        assert session.input_buf == "keep this whole line"
        assert session.cursor_pos == 4
    finally:
        session.close()


def test_ctrl_k_raw_control_byte_maps_to_the_switcher_key():
    assert parse_escape_sequence("\x0b") == ("CTRL_K", 1)


def test_typing_filters_live_sessions_and_backspace_widens_the_filter(tmp_path):
    session = _session(tmp_path)
    session._session_ui_state["alpha"] = {"title": "Alpha refactor"}
    session._session_ui_state["beta"] = {"title": "Beta docs"}
    try:
        session.handle_key("CTRL_K")
        _type(session, "bet")
        assert session._switcher_query == "bet"
        assert _ids(session) == ["beta"]

        session.handle_key("BACKSPACE")
        session.handle_key("BACKSPACE")
        session.handle_key("BACKSPACE")
        assert session._switcher_query == ""
        assert set(_ids(session)) >= {"alpha", "beta", TUI_DEFAULT_SESSION_ID}
    finally:
        session.close()


def test_up_and_down_move_the_selection_and_wrap(tmp_path):
    session = _session(tmp_path)
    session._session_ui_state["alpha"] = {"title": "Alpha"}
    session._session_ui_state["beta"] = {"title": "Beta"}
    try:
        session.handle_key("CTRL_K")
        count = len(session._switcher_items)
        assert count == 3
        session.handle_key("DOWN")
        assert session._switcher_index == 1
        session.handle_key("DOWN")
        session.handle_key("DOWN")
        assert session._switcher_index == 0
        session.handle_key("UP")
        assert session._switcher_index == count - 1
    finally:
        session.close()


def test_enter_hot_swaps_and_restores_each_sessions_draft_and_scroll(tmp_path):
    session = _session(tmp_path)
    session._session_ui_state["beta"] = {
        "title": "Beta docs", "draft": "beta draft text", "cursor": 5, "scroll": 3}
    session.input_buf = "alpha draft"
    session.cursor_pos = 2
    session.scroll_offset = 4
    try:
        session.handle_key("CTRL_K")
        _type(session, "beta")
        session.handle_key("ENTER")
        assert session._switcher_open is False
        assert session._active_session_id == "beta"
        assert session.input_buf == "beta draft text"
        assert session.cursor_pos == 5
        assert session.scroll_offset == 3
        origin = session._session_ui_state[TUI_DEFAULT_SESSION_ID]
        assert origin["draft"] == "alpha draft"
        assert origin["scroll"] == 4

        session.handle_key("CTRL_K")
        _type(session, "current")
        session.handle_key("ENTER")
        assert session._active_session_id == TUI_DEFAULT_SESSION_ID
        assert session.input_buf == "alpha draft"
        assert session.cursor_pos == 2
        assert session.scroll_offset == 4
    finally:
        session.close()


def test_enter_on_the_active_session_only_closes_the_overlay(tmp_path):
    session = _session(tmp_path)
    session.input_buf = "stay"
    try:
        session.handle_key("CTRL_K")
        session.handle_key("ENTER")
        assert session._switcher_open is False
        assert session._active_session_id == TUI_DEFAULT_SESSION_ID
        assert session.input_buf == "stay"
    finally:
        session.close()


def test_pasted_text_filters_the_switcher_and_leaves_the_prompt(tmp_path):
    session = _session(tmp_path)
    session.input_buf = "prompt"
    try:
        session.handle_key("CTRL_K")
        session.handle_paste("bet\nx")
        assert session._switcher_query == "bet x"
        assert session.input_buf == "prompt"
    finally:
        session.close()


def test_overlay_renders_attention_badges_and_the_filter_line(tmp_path):
    session = _session(tmp_path)
    session._session_ui_state["beta"] = {"title": "Beta docs", "attention": "failed"}
    session._session_ui_state["gamma"] = {
        "title": "Gamma", "attention": "waiting_permission"}
    # TUI-04 (WP-9015): the badge reflects an active task (`_task_running`),
    # not the session-lifetime `_running` flag.
    session._task_running = True
    try:
        session.handle_key("CTRL_K")
        frame = session.render_frame(width=110, height=30)
        assert "Switch session" in frame
        assert "[failed]" in frame
        assert "[perm]" in frame
        assert "[running]" in frame
        assert len(frame.split("\n")) == 30
    finally:
        session._task_running = False
        session.close()


def test_store_sessions_match_by_title_branch_and_fts_transcript(tmp_path):
    with session_store.SessionStore(tmp_path) as store:
        rec = store.create_session(title="Login bugfix",
                                   git_branch="feature/login")
        store.append_turn(rec.session_id, "user",
                          "please fix the zebracorn parser in auth.py")
    session = _session(tmp_path)
    try:
        session.handle_key("CTRL_K")
        _type(session, "login")
        rows = {row["session_id"]: row for row in session._switcher_items}
        assert rec.session_id in rows
        assert rows[rec.session_id]["git_branch"] == "feature/login"

        for _ in range(len("login")):
            session.handle_key("BACKSPACE")
        _type(session, "zebracorn")
        rows = {row["session_id"]: row for row in session._switcher_items}
        assert rec.session_id in rows
        assert "zebracorn" in rows[rec.session_id]["preview"]

        session.handle_key("ENTER")
        assert session._active_session_id == rec.session_id
        assert ("system", "switched to session: Login bugfix") in session.transcript
    finally:
        session.close()
