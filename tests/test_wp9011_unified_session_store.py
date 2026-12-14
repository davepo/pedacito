"""WP-9011: unified redacted SessionStore across GUI/TUI/CLI chat, multi-turn
continuity and the turn-failure ledger.

No model and no server are required: these tests exercise the pure ``State`` /
``SessionStore`` / ``TuiSession`` / CLI ``_SessionMirror`` paths directly.
"""
from __future__ import annotations

import io
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import config as config_mod
from pedacito import session_store
from pedacito.config import Config
from pedacito.gui import core
from pedacito.gui import jobs
from pedacito.gui.routes import sessions as sessions_routes


def _cfg() -> Config:
    cfg = Config()
    cfg.model = "qwen3-coder"
    cfg.active_profile = "default"
    cfg.context_tokens = 32768
    return cfg


# ------------------------------------------------------------------ SEC-05 ---
def test_thread_msg_extra_keys_preserve_route_and_run_metadata():
    for key in ("resolved_route", "route_badge", "site", "cancelled", "partial"):
        assert key in core._THREAD_MSG_EXTRA_KEYS, key


def test_scrub_thread_text_redacts_secrets():
    secret = "sk-ant-api03-ABCDEFGHIJKLMNOPQRSTUVWXYZ123456"
    scrubbed = core._scrub_thread_text(f"api_key={secret}", root=None)
    assert secret not in scrubbed
    # high-entropy assignment is replaced, but ordinary prose survives
    assert "hello" in core._scrub_thread_text("hello world", root=None)


def test_thread_file_persists_redacted_message_text(tmp_path):
    st = core.State()
    st.set_root(tmp_path)
    tid = st.thread_id
    secret = "ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ1234567890"
    st.add_message("user", f"use this token {secret} here")
    import json
    data = json.loads(core.threads_dir(tmp_path).joinpath(tid + ".json")
                      .read_text(encoding="utf-8"))
    assert secret not in json.dumps(data)
    st.delete_thread(tid)


# ----------------------------------------------------- mirror into SessionStore
def test_mirror_to_session_store_creates_one_gui_session(tmp_path):
    st = core.State()
    st.set_root(tmp_path)
    tid = st.thread_id
    st.add_message("user", "fix the login bug")
    st.add_message("assistant", "here is the patch")
    assert st.threads[tid].get("session_store_id")
    with session_store.SessionStore(tmp_path) as store:
        sess = store.get_session(st.threads[tid]["session_store_id"])
        assert sess is not None
        assert sess.mode == "gui"
        turns = store.list_turns(sess.session_id)
        roles = [t.role for t in turns]
        assert roles == ["user", "assistant"]
    st.delete_thread(tid)


def test_mirror_is_incremental_and_redacted(tmp_path):
    st = core.State()
    st.set_root(tmp_path)
    tid = st.thread_id
    secret = "AKIAIOSFODNN7EXAMPLE"
    st.add_message("user", f"token is {secret}")
    st.add_message("assistant", "done")
    sid = st.threads[tid]["session_store_id"]
    with session_store.SessionStore(tmp_path) as store:
        assert len(store.list_turns(sid)) == 2
        # a second (no-op) save must not re-mirror
        st.save_active_thread(force=True)
        assert len(store.list_turns(sid)) == 2
        assert secret not in store.list_turns(sid)[0].content
    st.delete_thread(tid)


# -------------------------------------------------------------------- E-03 ---
def test_record_turn_failure_persists_and_restores(tmp_path):
    st = core.State()
    st.set_root(tmp_path)
    st.record_turn_failure({"exit_code": 1, "error": "boom"})
    assert st.last_turn_failure == {"exit_code": 1, "error": "boom"}
    tid = st.thread_id
    # a fresh State (a GUI restart) restores the ledger from the thread file
    fresh = core.State()
    fresh.set_root(tmp_path)
    assert fresh.last_turn_failure == {"exit_code": 1, "error": "boom"}
    fresh.record_turn_failure(None)
    assert fresh.last_turn_failure is None
    fresh.delete_thread(tid)


def test_jobs_record_turn_failure_and_prior_context(tmp_path):
    core.STATE.set_root(tmp_path)
    try:
        jobs.record_turn_failure(exit_code=1, plan_issues=[],
                                 error="Auto stopped: 0/11 task(s) done.")
        assert core.STATE.last_turn_failure is not None
        assert core.STATE.last_turn_failure["exit_code"] == 1
        note = jobs._prior_failure_context()
        assert "0/11" in note
        cfg = config_mod.Config()
        got = jobs._begin_turn(cfg)
        assert got == note
        assert cfg._prior_turn_failure == note
        assert core.STATE.last_turn_failure is None  # cleared for the fresh turn
    finally:
        core.STATE.record_turn_failure(None)
        core.STATE.root = None


def test_plan_issue_text_formats_dict_and_object():
    from types import SimpleNamespace
    d = jobs._plan_issue_text({"task_index": 3, "severity": "ERROR",
                               "file": "a.md", "symbol": "f",
                               "message": "path_escape"})
    assert "task 3" in d and "path_escape" in d
    o = jobs._plan_issue_text(SimpleNamespace(task_index=0, severity="ERROR",
                                              file="", symbol="",
                                              message="blocked"))
    assert "blocked" in o


# ---------------------------------------------------- profile restore (E-08) ---
def test_saved_thread_profile_returns_most_recent(tmp_path):
    st = core.State()
    st.set_root(tmp_path)
    st.new_thread(profile="deepseek-flash")
    st.add_message("user", "hello")
    assert core.saved_thread_profile(tmp_path) == "deepseek-flash"
    st.delete_thread(st.thread_id)


# ---------------------------------------------------------- create_session ----
def test_create_session_loads_saved_project_threads(tmp_path):
    st = core.State()
    st.set_root(tmp_path)
    st.add_message("user", "saved project message")
    saved_tid = st.thread_id
    core.STATE.root = tmp_path
    try:
        tab = core.REGISTRY.create_session(title="New tab")
        assert tab.root == tmp_path
        assert saved_tid in tab.threads
        assert any(
            m["text"] == "saved project message"
            for m in tab.threads[saved_tid]["messages"]
        )
        assert tab.thread_id != saved_tid
        assert tab.messages == []
    finally:
        core.REGISTRY.remove(tab.session_id)
        core.STATE.root = None
        st.delete_thread(saved_tid)


# ------------------------------------------------------- import_session_turns -
def test_import_session_turns_loads_lineage(tmp_path):
    with session_store.SessionStore(tmp_path) as store:
        sess = store.create_session(title="Imported", mode="tui")
        store.append_turn(sess.session_id, "user", "question")
        store.append_turn(sess.session_id, "assistant", "answer")
        sid = sess.session_id
    st = core.State()
    st.set_root(tmp_path)
    tid = st.thread_id
    result = st.import_session_turns(sid)
    assert result["ok"] is True
    assert [m["text"] for m in st.messages] == ["question", "answer"]
    assert st.threads[tid]["session_store_id"] == sid
    st.delete_thread(tid)


# --------------------------------------------------------- session routes -----
def test_sessions_route_open_fork_export_delete(tmp_path):
    with session_store.SessionStore(tmp_path) as store:
        sess = store.create_session(title="Route test", mode="chat")
        store.append_turn(sess.session_id, "user", "turn one")
        store.append_turn(sess.session_id, "assistant", "turn two")
        sid = sess.session_id

    st = core.State()
    st.set_root(tmp_path)
    core.STATE.root = tmp_path
    try:
        code, body = sessions_routes._sessions_route(
            "POST", f"/api/sessions/{sid}/open", {}, {})
        assert code == 200 and body["ok"], body
        assert body["turns"] == 2

        code, body = sessions_routes._sessions_route(
            "POST", f"/api/sessions/{sid}/fork", {},
            {"branch": "fork-me"})
        assert code == 200 and body["ok"], body
        assert body["branch"] == "fork-me"

        code, body = sessions_routes._sessions_route(
            "GET", f"/api/sessions/{sid}/export", {"format": ["md"]}, None)
        assert code == 200 and body["ok"], body
        assert "turn one" in body["content"]

        code, body = sessions_routes._sessions_route(
            "GET", f"/api/sessions/{sid}/export", {"format": ["json"]}, None)
        assert code == 200 and body["ok"], body
        assert '"turn one"' in body["content"]

        code, body = sessions_routes._sessions_route(
            "POST", f"/api/sessions/{sid}/delete", {}, {})
        assert code == 200 and body["ok"], body
        with session_store.SessionStore(tmp_path) as store:
            assert store.get_session(sid) is None
    finally:
        core.STATE.root = None
        st.delete_thread(st.thread_id)


# -------------------------------------------------------------- TUI mirror ----
def test_tui_mirrors_turns_and_persists_history(tmp_path):
    from pedacito.tui import TuiSession
    sess = TuiSession(tmp_path, _cfg(), headless=True, width=100, height=24,
                      stdout=io.StringIO())
    try:
        sess._mirror_turn("user", "fix the bug")
        sess._mirror_turn("assistant", "patched")
        assert sess._store_sid
        with session_store.SessionStore(tmp_path) as store:
            turns = store.list_turns(sess._store_sid)
            assert [t.role for t in turns] == ["user", "assistant"]
        sess.command_history = ["/help", "first prompt"]
        sess.close()
        # a fresh session loads the bounded history from disk
        fresh = TuiSession(tmp_path, _cfg(), headless=True, width=100,
                           height=24, stdout=io.StringIO())
        try:
            assert fresh.command_history == ["/help", "first prompt"]
        finally:
            fresh.close()
    finally:
        if not sess._closed:
            sess.close()


def test_tui_resume_loads_session_into_transcript(tmp_path):
    from pedacito.tui import TuiSession
    from pedacito.tui.session import TUI_DEFAULT_SESSION_ID
    with session_store.SessionStore(tmp_path) as store:
        sess = store.create_session(title="resume me", mode="tui")
        store.append_turn(sess.session_id, "user", "prior question")
        store.append_turn(sess.session_id, "assistant", "prior answer")
        sid = sess.session_id
    tui = TuiSession(tmp_path, _cfg(), headless=True, width=100, height=24,
                     stdout=io.StringIO())
    try:
        assert tui._active_session_id == TUI_DEFAULT_SESSION_ID
        tui._resume(sid)
        assert tui._active_session_id == sid
        assert ("user", "prior question") in tui.transcript
        assert ("assistant", "prior answer") in tui.transcript
        assert tui.resume_context
    finally:
        tui.close()


def test_tui_active_store_session_falls_back_to_latest(tmp_path):
    from pedacito.tui import TuiSession
    with session_store.SessionStore(tmp_path) as store:
        sess = store.create_session(title="latest", mode="chat")
        store.append_turn(sess.session_id, "user", "x")
        sid = sess.session_id
    tui = TuiSession(tmp_path, _cfg(), headless=True, width=100, height=24,
                     stdout=io.StringIO())
    try:
        with session_store.SessionStore(tmp_path) as store:
            assert tui._active_store_session(store).session_id == sid
    finally:
        tui.close()


# ------------------------------------------------------- CLI one-session chat -
def test_cli_session_mirror_maintains_one_session(tmp_path):
    from pedacito.cli import dispatch
    mirror = dispatch._SessionMirror(tmp_path, "chat", "").start()
    try:
        assert mirror.session_id
        mirror.new_user_turn("first prompt")
        mirror.new_user_turn("second prompt")
        with session_store.SessionStore(tmp_path) as store:
            turns = store.list_turns(mirror.session_id)
            users = [t for t in turns if t.role == "user"]
            assert len(users) == 2
            # one session total, not one per turn
            assert len(store.list_sessions(mode="chat")) == 1
    finally:
        mirror.close()


# -------------------------------------------------- gather prior-failure note -
def test_prior_turn_failure_is_capped_and_readable(tmp_path):
    core.STATE.set_root(tmp_path)
    try:
        note = jobs._prior_failure_context()
        assert note == ""
        jobs.record_turn_failure(exit_code=1,
                                 error="x" * 4000,
                                 stderr="s" * 4000)
        note = jobs._prior_failure_context()
        assert "exit code: 1" in note
        assert len(note) <= jobs._PRIOR_FAILURE_MAX_CHARS
    finally:
        core.STATE.record_turn_failure(None)
        core.STATE.root = None
