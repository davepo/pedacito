"""Attached TUI pending decisions and frozen transcript navigation."""
import io

import pytest

from pedacito.control_ui import pending_state
from pedacito.tui import TuiSession, _display_width


class _TTY(io.StringIO):
    def isatty(self):
        return True


@pytest.fixture
def tui(tmp_path, monkeypatch):
    monkeypatch.setenv("PEDACITO_CHECK_FOR_UPDATES", "0")
    session = TuiSession(tmp_path, width=55, height=24, color=False,
                         stdin=_TTY(), stdout=_TTY(), lang="en")
    try:
        yield session
    finally:
        session.close()


@pytest.mark.parametrize("combined", [True, False])
def test_review_without_permission(tui, combined):
    state = pending_state(staged={"reviews": [{"review_id": "rev-9"}]})
    if not combined:
        state["pending_approvals"] = []
    state["context"] = {"tokens": {"total": 156}}
    tui._set_attachment("remote", state)
    frame = tui.render_frame()
    assert "[REVIEW]" in frame and "APPROVAL" not in frame
    assert "Permissions 0 · reviews 1 · 156 tokens" in frame.splitlines()[-3]
    assert "/hunks" in frame
    assert tui._session_attention() == "waiting_review"
    report = tui.status_report()
    assert "Pending review: rev-9" in report
    assert "Pending permission:" not in report


def test_mixed_decisions_counted_once_and_cleared(tui):
    state = pending_state(permissions=[{"id": "gate-7", "action": "run tests"}],
                          staged={"reviews": [{"review_id": "rev-9"}]})
    tui._set_attachment("remote", state)
    assert "[APPROVAL]" in tui.render_frame()
    assert "Permissions 1 · reviews 1" in tui.telemetry_lines()[0]
    report = tui.status_report()
    assert "Pending permission: gate-7 run tests" in report
    assert report.count("rev-9") == 1
    state.update(pending_state())
    assert "reviews 1" not in tui.render_frame()
    assert "rev-9" not in tui.status_report()


def test_scroll_keys_and_frozen_anchor_across_sidebar_transitions(tui):
    for i in range(1, 51):
        tui.append(f"row {i:03} " + "words " * 13, "assistant")
    tui._apply_event("llm_stream", {"delta_content": "live " * 156, "tokens_so_far": 156})
    tui.scroll_to_top()
    tui.scroll_transcript(-60)
    for width, sidebar in [(55, False), (99, True), (100, True), (100, False),
                           (120, True), (55, True)]:
        tui.set_size(width, 24)
        lines = tui.render_frame(sidebar=sidebar).splitlines()
        assert "row 021" in lines[3]
        assert any("156 tok" in line for line in lines)
        assert any("PgUp/PgDn / End / Esc" in line for line in lines)
        assert all(_display_width(line) == width for line in lines)
    tui.handle_key("END")
    assert "Scrolled back" not in tui.render_frame()
