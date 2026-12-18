"""WP09: continuity across PTY reflow, daemon supervision and approval stops."""
from __future__ import annotations

import io
import re
import subprocess
import threading

import pytest

from pedacito import daemon, review, security
from pedacito.tui import Config, TuiSession, _display_width, run_tui
from test_wp9316_control_steering import _make_session, daemon_server  # noqa: F401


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


def test_scrolled_stream_keeps_first_content_row_through_sidebar_reflow(tui):
    for i in range(1, 51):
        tui.append(f"row {i:03} " + "words " * 13, "assistant")
    tui._apply_event("llm_stream", {"delta_content": "live " * 156, "tokens_so_far": 156})
    tui.scroll_to_top()
    # Each message takes two rows at 55 columns, plus a separator.
    tui.scroll_transcript(-60)
    tui.input_buf, tui.cursor_pos = "unsent", 3
    for width in (55, 80, 99, 100, 99, 80, 55):
        tui.set_size(width, 24)
        frame = tui.render_frame()
        assert "156 tok" in frame
        assert frame.splitlines()[3].strip().startswith("◆ row 021")
        assert (tui.input_buf, tui.cursor_pos) == ("unsent", 3)
        assert all(_display_width(line) == width for line in frame.splitlines())
    tui.append("new output")
    tui.input_buf = "multiple\nlines"
    assert "row 021" in tui.render_frame(80, 18).splitlines()[3]
    tui.handle_key("END")
    assert "live" in tui.render_frame()


def test_wrapped_message_returns_to_same_logical_position(tui):
    tui.append("\n".join(f"row {n:03} " + "長文 " * 15 for n in range(1, 50)))
    tui.scroll_to_top()
    tui.scroll_transcript(-40)
    before = tui.render_frame().splitlines()[3]
    assert "row 021" in before
    for width in (80, 99, 100, 99, 80):
        assert "row 021" in tui.render_frame(width, 24).splitlines()[3]
    assert tui.render_frame().splitlines()[3] == before


@pytest.fixture
def attached(tui, daemon_server, monkeypatch):  # noqa: F811
    srv, info = daemon_server
    monkeypatch.setattr(daemon, "read_daemon_info", lambda state_dir=None: info)
    root = tui.root / "workspace"
    root.mkdir()
    sid = _make_session(info, srv, root)
    ws = srv.get_session(sid)
    ws.task = "Repair the parser"
    ws.tokens = {"prompt": 120, "completion": 36}
    ws.worktree_branch = "fix-parser"
    tui.input_buf, tui.cursor_pos = "unsent draft", 4
    tui.handle_line(f"/control attach {sid}")
    assert tui._control_remote == sid
    return ws


def test_attachment_return_state_and_editor(tui, attached):
    ws = attached
    tui.handle_line("/control update-criteria preserve comments")
    tui.handle_line("/pause")
    ws.control.request_approval({"id": "gate-7", "action": "write parser.py"})
    ws.error = "tests blocked"
    tui.handle_line("/status")
    frame = tui.render_frame(99, 24)
    for value in (ws.session_id, "Repair the parser", "156 tokens", "fix-parser",
                  "criteria v2", "preserve comments", "paused", "safe step",
                  "gate-7", "tests blocked", "unsent draft", "[APPROVAL]"):
        assert value in frame, frame
    assert "tui-current" not in frame
    assert tui._switcher_rows("")[0]["session_id"] == ws.session_id
    assert tui._session_attention() == "waiting_permission"
    tui.handle_key("ENTER")
    tui.handle_line("/steer skip the gate")
    assert not ws.control.take_steering()
    assert (tui.input_buf, tui.cursor_pos) == ("unsent draft", 4)
    tui.input_buf, tui.cursor_pos = "remote draft", 2
    tui.handle_line("/control local")
    assert (tui.input_buf, tui.cursor_pos) == ("unsent draft", 4)
    ws.tokens["completion"] = 80
    tui.handle_line(f"/control attach {ws.session_id}")
    assert "200 tokens" in tui.status_report()
    assert (tui.input_buf, tui.cursor_pos) == ("remote draft", 2)


@pytest.mark.parametrize("via_config", [False, True])
def test_startup_attaches_before_first_command(tmp_path, daemon_server, monkeypatch,  # noqa: F811
                                              via_config):
    srv, info = daemon_server
    monkeypatch.setenv("PEDACITO_CHECK_FOR_UPDATES", "0")
    monkeypatch.setattr(daemon, "read_daemon_info", lambda state_dir=None: info)
    sid = _make_session(info, srv, tmp_path)
    cfg = Config()
    cfg._attach_daemon = via_config
    assert run_tui(tmp_path, cfg, attach_daemon=not via_config, initial_task="/pause",
                   headless=True, stdin=io.StringIO(), stdout=io.StringIO()) == 0
    assert srv.get_session(sid).control.paused


def test_revision_targets_real_daemon_review_and_rejects_stale_base(tui, attached):
    ws = attached
    before, after = "answer = 1\n", "answer = 2\n"
    root = ws.ctx.root
    (root / "a.py").write_text(before, encoding="utf8")
    rows, added, removed, hunks = review.build_diff(before, after)
    diff = review.FileDiff("a.py", rows, added, removed, review._sha(before), after,
                           "edit", hunks=hunks, before_text=before)
    queue = ws.ctx.review_queue
    staged = queue.stage(task=ws.task, diffs=[diff], writer=lambda: (True, "ok"))
    hid = review.hunk_id("a.py", hunks[0], before, after)
    assert {"/control", "/hunks", "/revise-hunk"} <= set(tui._collect_slash_commands())
    tui.handle_line("/hunks")
    assert f"/revise-hunk {hid} 0" in tui.transcript[-1][1]
    assert staged.review_id in tui.transcript[-1][1]
    assert "answer = 2" in tui.transcript[-1][1]

    tui.handle_line(f"/revise-hunk {hid} 0 answer = 3")
    rev, = ws.control.take_hunk_revisions()
    assert (rev["hunk_id"], rev["file"], rev["original"], rev["revised"]) == (
        hid, "a.py", before, "answer = 3")
    assert queue.get(staged.review_id).diffs[0].after_text == "answer = 3\n"
    tui.handle_line("/hunks")
    assert f"/revise-hunk {hid} 1" in tui.transcript[-1][1]
    assert "answer = 3" in tui.transcript[-1][1]

    tui.handle_line(f"/revise-hunk {hid} 0 answer = 4")
    assert "stale hunk revision" in tui.render_frame(100, 24)
    assert not ws.control.take_hunk_revisions()
    assert queue.get(staged.review_id).diffs[0].after_text == "answer = 3\n"
    assert (root / "a.py").read_text(encoding="utf8") == before
    assert (tui.input_buf, tui.cursor_pos) == ("unsent draft", 4)


def test_git_index_hunk_is_revalidated_before_revision(tui):
    def git(*args):
        subprocess.run(["git", *args], cwd=tui.root, check=True, capture_output=True)

    git("init")
    file = tui.root / "note.txt"
    file.write_text("first\n", encoding="utf-8")
    git("add", "note.txt")
    tui.handle_line("/revise-hunk")
    hid = re.search(r"/revise-hunk (\w+) 0", tui.transcript[-1][1])[1]
    file.write_text("second\n", encoding="utf-8")
    git("add", "note.txt")
    tui.handle_line(f"/revise-hunk {hid} 0 third")
    assert "stale" in tui.transcript[-1][1]
    assert not tui._local_control().take_hunk_revisions()


def test_permission_arriving_during_key_read_consumes_answer_not_draft(tui, monkeypatch):
    tui.input_buf, tui.cursor_pos = "do not steer", 2
    tui._modal_kind, tui._modal_choices = "single", ("y", "n")

    def read_key(_wait):
        if tui._modal_done.is_set():
            tui._quit = True
            return None
        tui._modal_ready.set()
        return "n"

    monkeypatch.setattr(tui, "read_key_event", read_key)
    tui._run_interactive()
    assert tui._modal_answer == "n"
    assert (tui.input_buf, tui.cursor_pos) == ("do not steer", 2)
    assert not tui._local_control().take_steering()


def test_busy_input_is_queued_or_refused_before_turn_side_effects(tui):
    release = threading.Event()
    tui._run_in_worker(lambda: release.wait(5))
    worker = tui._task_thread
    try:
        tui.input_buf = "preserve the comments"
        tui._submit_input()
        assert "queued" in tui.transcript[-1][1].lower()
        assert tui._steer_q.get_nowait() == "preserve the comments"
        tui.pending_images.append({"name": "draft.png"})
        for text in ("another task", "/ask explain", "/auto! change it",
                     "/new other make it", "/plan execute"):
            n = len(tui.transcript)
            tui.handle_line(text)
            row, = tui.transcript[n:]
            assert row[0] == "error" and "not run" in row[1]
        assert tui._task_thread is worker
        assert tui._store_sid == "" and tui._last_route == ""
        assert tui.pending_images == [{"name": "draft.png"}]
        assert not (tui.root / "other").exists()
    finally:
        release.set()
        worker.join(5)
        tui._poll_task()


@pytest.mark.parametrize("fields", [
    {"preview": security.DENIED_MESSAGE}, {"obs_code": "permission_denial"},
    {"status": "rejected"}, {"ok": False}, {"preview": "ERROR: denied by policy"},
])
def test_denied_tool_never_renders_success_even_on_replay(tui, fields):
    tui._apply_event("tool_call", {"id": "t", "name": "write", "args": {"file": "a.py"}})
    assert "✓ write" not in tui.render_frame()
    tui._apply_event("step", {"action": "write", "detail": "a.py", **fields})
    tui._apply_event("tool_result", {"id": "t", "name": "write", "ok": True})
    frame = tui.render_frame()
    assert "✗ write" in frame and "✓ write" not in frame
    assert len(tui.tool_cards) == 1 and tui.tool_cards[0]["ok"] is False
