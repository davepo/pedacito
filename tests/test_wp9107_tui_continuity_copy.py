"""WP-9107 (Task 7B) — TUI /copy clipboard, _hot_swap_session / _resume
continuity (_store_sid, single-entry diff/chevron preservation, LH1 context),
mid-run /btw + /queue + steering, and cancelled-run /undo continuity.
"""
from __future__ import annotations

import base64
import io
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import btw as btw_mod  # noqa: E402
from pedacito import checkpoints as checkpoints_mod  # noqa: E402
from pedacito import explain as explain_mod  # noqa: E402
from pedacito import index as index_mod  # noqa: E402
from pedacito import loop  # noqa: E402
from pedacito import session_store  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.tui import TuiSession  # noqa: E402
from pedacito.tui import commands as tui_commands  # noqa: E402
from pedacito.tui.session import TUI_DEFAULT_SESSION_ID  # noqa: E402


class _TtyIn(io.StringIO):
    def isatty(self):
        return True


class _TtyOut(io.StringIO):
    def isatty(self):
        return True


class _FakeClient:
    last_prompt_tokens = 1024
    last_completion_tokens = 128
    last_tok_per_s = 40.0
    avg_tok_per_s = 40.0
    context_tokens = 32768
    active_model_role = "qwen3-coder (coding)"
    stats = {"calls": 1, "prompt_tokens": 1024, "completion_tokens": 128,
             "cached_tokens": 0, "cache_write_tokens": 0, "seconds": 1.0,
             "cost": 0.0, "by_site": {}}

    def __init__(self):
        self.cancel_event = None
        self.echo_stream = True

    @property
    def context_utilization_pct(self):
        return 3.1

    @property
    def cache_hit_pct(self):
        return 0.0

    def telemetry(self):
        return {
            "last_prompt_tokens": self.last_prompt_tokens,
            "last_completion_tokens": self.last_completion_tokens,
            "last_tok_per_s": self.last_tok_per_s,
            "avg_tok_per_s": self.avg_tok_per_s,
            "context_tokens": self.context_tokens,
            "context_utilization_pct": self.context_utilization_pct,
            "session_prompt_tokens": self.stats["prompt_tokens"],
            "session_completion_tokens": self.stats["completion_tokens"],
            "cache_hit_pct": self.cache_hit_pct,
            "active_model_role": self.active_model_role,
            "ttft_s": 0.2, "prefill_tok_per_sec": 500.0,
            "decode_tok_per_sec": 40.0,
        }

    def set_cancel_event(self, event):
        self.cancel_event = event

    def cancel(self):
        pass


def _cfg(**overrides) -> Config:
    cfg = Config(check_for_updates=False)
    cfg.model = "qwen3-coder"
    cfg.active_profile = "default"
    cfg.context_tokens = 32768
    cfg.auto_route_specialties = False
    cfg.auto_evict_servers = False
    for k, v in overrides.items():
        setattr(cfg, k, v)
    return cfg


def _session(tmp_path, *, interactive: bool = False, color: bool | None = False,
             width: int = 120, height: int = 30, cfg: Config | None = None,
             stdin=None, stdout=None) -> TuiSession:
    if stdin is None:
        stdin = _TtyIn("") if interactive else io.StringIO("")
    if stdout is None:
        stdout = _TtyOut() if interactive else io.StringIO()
    return TuiSession(
        tmp_path,
        cfg or _cfg(),
        client=_FakeClient(),
        headless=not interactive,
        stdin=stdin,
        stdout=stdout,
        width=width,
        height=height,
        color=color,
    )


def _transcript_text(session: TuiSession) -> str:
    return "\n".join(line for _kind, line in session.transcript)


# --------------------------------------------------------------------------- #
# 1. /copy native clipboard execution & honest headless failure
# --------------------------------------------------------------------------- #

def test_copy_prefers_native_clipboard_over_osc52(tmp_path, monkeypatch):
    stdout = _TtyOut()
    session = _session(tmp_path, interactive=True, stdout=stdout)
    calls: list[tuple[list[str], bytes]] = []

    def fake_run(argv, input=b"", capture_output=False, timeout=None, **kw):
        calls.append((list(argv), input))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(tui_commands.os, "name", "posix")
    monkeypatch.setattr(tui_commands.sys, "platform", "linux")
    try:
        session.append("First reply to copy", "assistant")
        monkeypatch.setattr(subprocess, "run", fake_run)
        session.handle_line("/copy")
        assert calls == [(["wl-copy"], b"First reply to copy")]
        # Native tool succeeded, so OSC 52 was not emitted over stdout.
        assert "\x1b]52;" not in stdout.getvalue()
        assert session.transcript[-1] == (
            "receipt", "copied 19 chars to the clipboard (wl-copy)."
        )
    finally:
        session.close()


def test_copy_tries_xclip_and_xsel_when_wl_copy_unavailable(tmp_path, monkeypatch):
    session = _session(tmp_path, interactive=False)
    tried: list[list[str]] = []

    def fake_run(argv, input=b"", capture_output=False, timeout=None, **kw):
        tried.append(list(argv))
        if argv[0] == "xsel":
            return SimpleNamespace(returncode=0)
        return SimpleNamespace(returncode=1)

    monkeypatch.setattr(tui_commands.os, "name", "posix")
    monkeypatch.setattr(tui_commands.sys, "platform", "linux")
    try:
        session.append("Copy via xsel", "assistant")
        monkeypatch.setattr(subprocess, "run", fake_run)
        session.handle_line("/copy")
        assert tried == [
            ["wl-copy"],
            ["xclip", "-selection", "clipboard"],
            ["xclip"],
            ["xsel", "--clipboard", "--input"],
        ]
        assert session.transcript[-1] == (
            "receipt", "copied 13 chars to the clipboard (xsel)."
        )
    finally:
        session.close()


@pytest.mark.parametrize(
    ("os_name", "platform", "expected_argv", "expected_name"),
    [
        ("nt", "win32", ["clip"], "clip"),
        ("posix", "darwin", ["pbcopy"], "pbcopy"),
    ],
)
def test_copy_platform_native_tools_pbcopy_and_clip(
    tmp_path, monkeypatch, os_name, platform, expected_argv, expected_name
):
    session = _session(tmp_path, interactive=True)
    calls: list[list[str]] = []

    def fake_run(argv, input=b"", capture_output=False, timeout=None, **kw):
        calls.append(list(argv))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(tui_commands.os, "name", os_name)
    monkeypatch.setattr(tui_commands.sys, "platform", platform)
    try:
        session.append("Platform text", "assistant")
        monkeypatch.setattr(subprocess, "run", fake_run)
        session.handle_line("/copy")
        assert calls == [expected_argv]
        assert f"({expected_name})" in session.transcript[-1][1]
    finally:
        session.close()


def test_copy_falls_back_to_osc52_only_on_real_interactive_tty(tmp_path, monkeypatch):
    stdout = _TtyOut()
    session = _session(tmp_path, interactive=True, stdout=stdout)

    def fail_run(*args, **kwargs):
        raise FileNotFoundError("no native clipboard")

    monkeypatch.setattr(subprocess, "run", fail_run)
    try:
        session.append("TTY fallback text", "assistant")
        session.handle_line("/copy")
        expected_b64 = base64.b64encode(b"TTY fallback text").decode("ascii")
        assert f"\x1b]52;c;{expected_b64}\x1b\\" in stdout.getvalue()
        assert session.transcript[-1] == (
            "receipt", "copied 17 chars to the clipboard (OSC 52)."
        )
    finally:
        session.close()


def test_copy_fails_honestly_in_headless_mode_with_no_clipboard(tmp_path, monkeypatch):
    stdout = io.StringIO()
    session = _session(tmp_path, interactive=False, stdout=stdout)

    def fail_run(*args, **kwargs):
        raise FileNotFoundError("missing clipboard binary")

    monkeypatch.setattr(subprocess, "run", fail_run)
    try:
        session.append("Headless reply", "assistant")
        session.handle_line("/copy")
        kind, msg = session.transcript[-1]
        assert kind == "error"
        assert "copied" not in msg.lower()
        assert "no clipboard mechanism available" in msg.lower()
        assert "\x1b]52;" not in stdout.getvalue()
    finally:
        session.close()


def test_copy_code_extracts_last_fenced_block(tmp_path, monkeypatch):
    session = _session(tmp_path, interactive=False)
    copied: list[bytes] = []

    def fake_run(argv, input=b"", capture_output=False, timeout=None, **kw):
        copied.append(input)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(tui_commands.os, "name", "posix")
    monkeypatch.setattr(tui_commands.sys, "platform", "linux")
    try:
        session.append(
            "Explanation\n```python\nfirst()\n```\nMore text\n```python\nsecond()\n```",
            "assistant",
        )
        monkeypatch.setattr(subprocess, "run", fake_run)
        session.handle_line("/copy code")
        assert copied == [b"second()\n"]
    finally:
        session.close()


# --------------------------------------------------------------------------- #
# 2. _resume() & _hot_swap_session(): _store_sid, single-entry diff/chevrons,
#    and LH1 conversation context continuity across GUI / CLI / TUI sessions
# --------------------------------------------------------------------------- #

def test_resume_updates_store_sid_and_preserves_single_entry_diff_and_chevrons(tmp_path):
    diff_reply = (
        "Applied patch:\n"
        "```diff\n"
        "--- a/app.py\n"
        "+++ b/app.py\n"
        "@@ -1 +1 @@\n"
        "-old = 1\n"
        "+new = 2\n"
        "```\n"
        "All done."
    )
    multiline_user = "First user line\nSecond user line"
    with session_store.SessionStore(tmp_path) as store:
        sess = store.create_session(title="Diff session", mode="gui")
        store.append_turn(sess.session_id, "user", multiline_user)
        store.append_turn(sess.session_id, "assistant", diff_reply)
        sid = sess.session_id

    session = _session(tmp_path, interactive=True, color=False, width=120, height=30)
    try:
        session.handle_line(f"/resume {sid}")
        assert session._active_session_id == sid
        assert session._store_sid == sid

        # Single-entry transcript entries (never split line-by-line).
        user_entries = [b for k, b in session.transcript if k == "user"]
        asst_entries = [b for k, b in session.transcript if k == "assistant"]
        assert user_entries == [multiline_user]
        assert asst_entries == [diff_reply]

        # Rendering keeps a single leading chevron on line 1 and keeps the diff
        # fence intact (no raw ```diff fence and no ◆ prefix on diff lines).
        rows = session._all_transcript_rows(80)
        assert rows[0] == "\u00bb First user line"
        assert any("Applied patch:" in r and r.startswith("\u25c6 ") for r in rows)
        assert "  --- a/app.py" in rows
        assert "  +++ b/app.py" in rows
        assert "  -old = 1" in rows
        assert "  +new = 2" in rows
        # Fence markers are consumed by diff rendering (never leaked raw).
        assert not any("```diff" in r for r in rows)
        # Never doubles chevrons even if stored user text starts with » .
        assert not any("\u00bb \u00bb" in r for r in rows)

        # Follow-up mirror writes into the SAME resumed SessionStore session.
        session._mirror_turn("user", "Follow-up turn")
        with session_store.SessionStore(tmp_path, read_only=True) as store:
            turns = store.list_turns(sid)
            assert [t.content for t in turns] == [
                multiline_user, diff_reply, "Follow-up turn"
            ]
    finally:
        session.close()


def test_hot_swap_session_updates_store_sid_and_single_entry_transcript(tmp_path):
    with session_store.SessionStore(tmp_path) as store:
        s1 = store.create_session(title="Session One", mode="cli")
        store.append_turn(s1.session_id, "user", "Line A\nLine B")
        store.append_turn(
            s1.session_id,
            "assistant",
            "```diff\n--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n-a\n+b\n```",
        )
        sid1 = s1.session_id

    session = _session(tmp_path, interactive=True)
    try:
        session._hot_swap_session(sid1, "Session One")
        assert session._active_session_id == sid1
        assert session._store_sid == sid1
        assert ("user", "Line A\nLine B") in session.transcript
        assert any(
            k == "assistant" and "```diff" in body and "-a\n+b" in body
            for k, body in session.transcript
        )

        # Follow-up mirror stays in sid1.
        session._mirror_turn("user", "continue in s1")
        with session_store.SessionStore(tmp_path, read_only=True) as store:
            assert len(store.list_sessions()) == 1
            assert store.list_turns(sid1)[-1].content == "continue in s1"

        # Hot-swapping to an unsaved tab must not keep sid1's _store_sid.
        session._hot_swap_session(TUI_DEFAULT_SESSION_ID, "current session")
        assert session._active_session_id == TUI_DEFAULT_SESSION_ID
        assert session._store_sid == ""
    finally:
        session.close()


def test_resume_and_followup_turns_carry_lh1_context_without_duplicating_current(
    tmp_path, monkeypatch
):
    with session_store.SessionStore(tmp_path) as store:
        sess = store.create_session(title="Architecture session", mode="gui")
        store.append_turn(
            sess.session_id,
            "user",
            "Propose two cache designs. Constraint: MUST keep LFU-42 eviction.",
        )
        t2 = store.append_turn(
            sess.session_id,
            "assistant",
            "Decision: Option B keeps LFU-42 eviction and avoids global locks.",
        )
        store.archive_compaction_segment(
            sess.session_id,
            pre_turn_id=t2.turn_id,
            handoff_brief="Agreed on Option B with constraint MUST keep LFU-42 eviction.",
        )
        sid = sess.session_id

    captured_ask_ctx: list[str] = []
    captured_task_prompts: list[tuple[str, str]] = []
    captured_auto_ctx: list[str] = []

    def fake_answer(agent, question, verbose=False, stream=True):
        captured_ask_ctx.append(str(getattr(agent.cfg, "_conversation_context", "") or ""))
        return "We agreed on Option B with LFU-42."

    def fake_run_task(root, cfg, client, agent, idx, prompt, apply=True, images=None):
        captured_task_prompts.append(
            (prompt, str(getattr(cfg, "_conversation_context", "") or ""))
        )
        return SimpleNamespace(reply="Implemented Option B.", results=[], changed=[], steps=[])

    def fake_run_loop(root, cfg, client, idx, plan_path, **kw):
        captured_auto_ctx.append(str(getattr(cfg, "_conversation_context", "") or ""))
        return 0

    monkeypatch.setattr(explain_mod, "answer", fake_answer)
    monkeypatch.setattr(loop, "run_task", fake_run_task)
    monkeypatch.setattr(loop, "generate_tasks", lambda *a, **kw: ["Add LFU-42 tests"])
    monkeypatch.setattr(loop, "run_loop", fake_run_loop)

    session = _session(tmp_path, interactive=False, cfg=_cfg(permission_mode="accept-edits"))
    try:
        session.handle_line(f"/resume {sid}")
        # Context is already seeded right after /resume.
        seeded = str(getattr(session.cfg, "_conversation_context", "") or "")
        assert "LFU-42" in seeded

        # 1. Follow-up /ask carries LH1 context and excludes the current submission.
        ask_q = "UNIQUE_ASK_TURN_901 Which eviction policy did we pick?"
        session.handle_line(f"/ask {ask_q}")
        assert len(captured_ask_ctx) == 1
        assert "LFU-42" in captured_ask_ctx[0]
        assert "UNIQUE_ASK_TURN_901" not in captured_ask_ctx[0]

        # 2. Follow-up Task carries LH1 context without duplicating resume_context in prompt.
        task_q = "UNIQUE_TASK_TURN_902 Implement cache module"
        session.run_task(task_q)
        assert len(captured_task_prompts) == 1
        prompt_arg, task_ctx = captured_task_prompts[0]
        assert prompt_arg == task_q
        assert "LFU-42" in task_ctx
        assert "UNIQUE_ASK_TURN_901" in task_ctx
        assert "UNIQUE_TASK_TURN_902" not in task_ctx

        # 3. Intentional identical second message keeps prior occurrence in context
        #    while excluding the current turn ID.
        session.run_task(task_q)
        assert len(captured_task_prompts) == 2
        prompt_arg2, task_ctx2 = captured_task_prompts[1]
        assert prompt_arg2 == task_q
        assert task_ctx2.count("UNIQUE_TASK_TURN_902") == 1

        # 4. Follow-up /auto! also receives the active-branch LH1 context.
        session.handle_line("/auto! Add LFU-42 verification tests")
        assert len(captured_auto_ctx) == 1
        assert "LFU-42" in captured_auto_ctx[0]
        assert "Add LFU-42 verification tests" not in captured_auto_ctx[0]

        # Every turn remained anchored to the resumed _store_sid.
        assert session._store_sid == sid
        with session_store.SessionStore(tmp_path, read_only=True) as store:
            assert len(store.list_sessions()) == 1
    finally:
        session.close()


def test_fork_and_branch_carry_lh1_context_without_sibling_bleed(
    tmp_path, monkeypatch
):
    with session_store.SessionStore(tmp_path) as store:
        sess = store.create_session(title="Forkable", mode="gui")
        t1 = store.append_turn(sess.session_id, "user", "Use SQLite WAL mode.")
        t2 = store.append_turn(
            sess.session_id,
            "assistant",
            "Confirmed: we will use SQLite WAL mode.",
            parent_turn_id=t1.turn_id,
        )
        store.append_turn(
            sess.session_id,
            "user",
            "Actually switch to Postgres-only later.",
            parent_turn_id=t2.turn_id,
        )
        sid = sess.session_id
        fork_at = t2.turn_id

    captured_ctx: list[str] = []

    def fake_answer(agent, question, verbose=False, stream=True):
        captured_ctx.append(str(getattr(agent.cfg, "_conversation_context", "") or ""))
        return "Using WAL."

    monkeypatch.setattr(explain_mod, "answer", fake_answer)

    session = _session(tmp_path, interactive=False)
    try:
        session.handle_line(f"/resume {sid}")
        session.handle_line(f"/fork wal-branch {fork_at}")
        assert session._store_sid == sid
        assert session._active_session_id == sid

        fork_ctx = str(getattr(session.cfg, "_conversation_context", "") or "")
        assert "SQLite WAL" in fork_ctx
        assert "Postgres-only" not in fork_ctx

        # Mutate the sibling 'main' branch directly in SessionStore.
        with session_store.SessionStore(tmp_path) as store:
            store.append_turn(
                sid, "user", "SIBLING_BLEED_MARKER on main", branch_name="main"
            )

        # Follow-up on 'wal-branch' must never see main's sibling turn.
        session.handle_line("/ask Confirm storage engine")
        assert len(captured_ctx) == 1
        assert "SQLite WAL" in captured_ctx[0]
        assert "SIBLING_BLEED_MARKER" not in captured_ctx[0]
        assert "Postgres-only" not in captured_ctx[0]

        # Switching back to 'main' updates transcript and LH1 context to main.
        session.handle_line("/branch main")
        main_ctx = str(getattr(session.cfg, "_conversation_context", "") or "")
        assert "SIBLING_BLEED_MARKER" in main_ctx
    finally:
        session.close()


# --------------------------------------------------------------------------- #
# 3. Mid-run /btw + /queue + steering & cancelled-run /undo continuity
# --------------------------------------------------------------------------- #

def test_mid_run_btw_queue_and_steering_end_to_end(tmp_path, monkeypatch):
    session = _session(tmp_path, interactive=True)
    session._evict_servers = lambda: None
    session._ensure_backend = lambda: (session.client, None, None)
    task_started = threading.Event()
    release_task = threading.Event()
    second_done = threading.Event()
    ran_prompts: list[str] = []
    captured_steer: list[str] = []

    def fake_run_task(root, cfg, client, agent, idx, prompt, apply=True, images=None):
        ran_prompts.append(prompt)
        if len(ran_prompts) == 1:
            task_started.set()
            release_task.wait(timeout=10.0)
            q = getattr(cfg, "_steer", None)
            if q is not None:
                while not q.empty():
                    captured_steer.append(q.get_nowait())
        else:
            second_done.set()
        return SimpleNamespace(reply=f"done: {prompt}", results=[], changed=[], steps=[])

    monkeypatch.setattr(loop, "run_task", fake_run_task)
    monkeypatch.setattr(
        btw_mod,
        "ask_btw",
        lambda *a, **kw: SimpleNamespace(ok=True, answer="ephemeral btw answer", error=""),
    )

    try:
        session.run_task("primary task")
        assert task_started.wait(timeout=10.0)
        assert session._task_running is True

        # 1. Mid-run /btw runs live, never steered and never written to transcript/store.
        session.input_buf = "/btw what is foo?"
        session.cursor_pos = len(session.input_buf)
        session._submit_input()
        deadline = time.monotonic() + 10.0
        while session.btw_busy and time.monotonic() < deadline:
            time.sleep(0.01)
        assert session.btw_answer == "ephemeral btw answer"
        assert "what is foo?" not in _transcript_text(session)

        # 2. Mid-run /queue add queues a follow-up instead of steering.
        session.input_buf = "/queue add queued follow-up"
        session.cursor_pos = len(session.input_buf)
        session._submit_input()
        assert [item["text"] for item in session._prompt_queue] == ["queued follow-up"]

        # 3. Mid-run plain text routes into cfg._steer.
        session.input_buf = "keep changes minimal"
        session.cursor_pos = len(session.input_buf)
        session._submit_input()

        # Unblock task 1 -> poll until task 1 finishes & drains queued task 2.
        release_task.set()
        deadline = time.monotonic() + 10.0
        while (session._task_running or not second_done.is_set()) and time.monotonic() < deadline:
            session._poll_task()
            time.sleep(0.01)

        assert second_done.is_set()
        assert captured_steer == ["keep changes minimal"]
        assert ran_prompts == ["primary task", "queued follow-up"]
        assert session._prompt_queue == []
    finally:
        release_task.set()
        session.close()


def test_cancelled_run_does_not_drain_queued_prompts(tmp_path, monkeypatch):
    session = _session(tmp_path, interactive=True)
    session._evict_servers = lambda: None
    session._ensure_backend = lambda: (session.client, None, None)
    started = threading.Event()
    release = threading.Event()
    ran_prompts: list[str] = []

    def fake_run_task(root, cfg, client, agent, idx, prompt, apply=True, images=None):
        ran_prompts.append(prompt)
        started.set()
        release.wait(timeout=10.0)
        # Even if a task returns normally right after cancel_event is set,
        # the queue must NOT auto-fire after cancellation.
        return SimpleNamespace(reply="", results=[], changed=[], steps=[])

    monkeypatch.setattr(loop, "run_task", fake_run_task)
    try:
        session.run_task("first run")
        assert started.wait(timeout=10.0)

        session.input_buf = "/queue add do not auto fire"
        session.cursor_pos = len(session.input_buf)
        session._submit_input()
        assert len(session._prompt_queue) == 1

        session._cancel_task()
        assert session._cancel_event.is_set()
        release.set()

        deadline = time.monotonic() + 10.0
        while session._task_running and time.monotonic() < deadline:
            session._poll_task()
            time.sleep(0.01)

        assert not session._task_running
        assert ran_prompts == ["first run"]
        assert [i["text"] for i in session._prompt_queue] == ["do not auto fire"]
    finally:
        release.set()
        session.close()


def test_undo_after_cancelled_partial_edits_reverts_only_cancelled_run(
    tmp_path, monkeypatch
):
    app_py = tmp_path / "app.py"
    app_py.write_text("v0 = 0\n", encoding="utf-8")
    idx = index_mod.build(
        [str(tmp_path)], _cfg(), client=None, root=tmp_path, summarise=False, verbose=False
    )
    idx.save()

    # Completed Run 1 -> v1 = 1
    checkpoints_mod.create_checkpoint(tmp_path, "pre: run 1", mode="task")
    app_py.write_text("v1 = 1\n", encoding="utf-8")
    checkpoints_mod.create_checkpoint(tmp_path, "post: run 1", mode="task")

    # Run 2 in TUI makes partial edits and is cancelled inside execute_step.
    def fake_run_ladder(root, cfg, client, agent, idx_arg, task, **kw):
        app_py.write_text("broken partial edit\n", encoding="utf-8")
        raise loop.CancelledError("Stopped by user")

    monkeypatch.setattr(loop, "_run_ladder", fake_run_ladder)
    monkeypatch.setattr(
        loop, "_specialist_route",
        lambda root, cfg, client, agent, idx_arg, task, is_repair: (client, agent),
    )

    cfg = _cfg(execution_mode="two_phase", checkpoints=True)
    session = _session(tmp_path, interactive=False, cfg=cfg)
    try:
        session.apply = True
        session.run_task("edit app.py")
        assert app_py.read_text(encoding="utf-8") == "broken partial edit\n"

        # /undo reverts ONLY the cancelled partial edits back to Run 1's v1 = 1.
        session.handle_line("/undo")
        assert app_py.read_text(encoding="utf-8") == "v1 = 1\n"
        assert "undo: back to" in _transcript_text(session)

        # Even /undo --force after a cancelled run never jumps back to v0.
        session.run_task("edit app.py again")
        assert app_py.read_text(encoding="utf-8") == "broken partial edit\n"
        session.handle_line("/undo --force")
        assert app_py.read_text(encoding="utf-8") == "v1 = 1\n"
    finally:
        session.close()
