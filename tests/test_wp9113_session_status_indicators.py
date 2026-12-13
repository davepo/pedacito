"""WP-9113: Compact, reliable session status indicators with descriptive tooltips.

Covers:
1. SessionStore.update_session_metadata atomic patch merge.
2. Subagent child session status persistence on create & follow-up.
3. GUI core State lifecycle persistence (`last_status`) and REGISTRY live lookup
   (`running`, `waiting_subagent`, `waiting_permission`, `waiting_review`,
   `paused_rate_limit`).
4. `/api/sessions` and `/api/sessions/search` normalized `status` field.
5. Frontend `sessions.js` status glyphs/tooltips and 7-locale key parity.
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from pedacito import config as config_mod  # noqa: E402
from pedacito import domcheck, session_store  # noqa: E402
from pedacito.gui import core  # noqa: E402
from pedacito.gui import server as gui_server  # noqa: E402
from pedacito.tools import execution as exec_mod  # noqa: E402

# ruff: noqa: F811
from test_gui import gui as _shared_gui  # noqa: F401, E402

ROOT = Path(__file__).resolve().parents[1]
LOCALES = ROOT / "pedacito" / "locales"
STATIC = ROOT / "pedacito" / "gui" / "static"

_HAS_PW = domcheck.available()[0]
requires_pw = pytest.mark.skipif(
    not _HAS_PW, reason="Playwright + Chromium not installed"
)


@pytest.fixture
def gui(_shared_gui):  # noqa: F811
    return _shared_gui


# ------------------------------------ 1. SessionStore.update_session_metadata

def test_update_session_metadata_merges_atomically_preserving_turns_and_title(tmp_path):
    with session_store.SessionStore(tmp_path) as store:
        sess = store.create_session(
            title="Keep this title",
            mode="gui",
            metadata={"gui_tab_id": "gui-default", "keep_me": 42},
        )
        t1 = store.append_turn(sess.session_id, "user", "hello")
        t2 = store.append_turn(sess.session_id, "assistant", "world")

        assert store.update_session_metadata(
            sess.session_id, {"last_status": "running", "extra": "ok"}
        ) is True

        rec = store.get_session(sess.session_id)
        assert rec is not None
        assert rec.title == "Keep this title"
        assert rec.metadata["gui_tab_id"] == "gui-default"
        assert rec.metadata["keep_me"] == 42
        assert rec.metadata["last_status"] == "running"
        assert rec.metadata["extra"] == "ok"

        turns = store.lineage(sess.session_id)
        assert [t.turn_id for t in turns] == [t1.turn_id, t2.turn_id]

        # Nonexistent session / empty inputs return False without raising.
        assert store.update_session_metadata("ses_missing", {"last_status": "done"}) is False
        assert store.update_session_metadata("", {"last_status": "done"}) is False
        assert store.update_session_metadata(sess.session_id, {}) is False


# ------------------------------------ 2. Subagent status persistence ---------

def test_persist_child_session_turns_persists_status_on_create_and_followup(tmp_path):
    with session_store.SessionStore(tmp_path) as store:
        parent = store.create_session(title="Parent session", mode="gui")

    cfg = SimpleNamespace(
        log_sessions=True,
        _parent_store_id=parent.session_id,
        _parent_tab_id="gui-default",
    )
    exec_mod._persist_child_session_turns(
        tmp_path,
        cfg,
        session_id="ses_sub_status_1",
        is_followup=False,
        role="explore",
        profile_name="fast-9b",
        model_id="Qwopus3.5-9B-Coder-GGUF-Q6_K",
        parent_session_id="gui-default",
        brief="Inspect diagnostics.py",
        reply="Found 0 leaks",
        evidence_scope=("pedacito/diagnostics.py",),
        status="done",
    )

    with session_store.SessionStore(tmp_path, read_only=True) as store:
        rec = store.get_session("ses_sub_status_1")
        assert rec is not None
        orig_title = rec.title
        assert rec.metadata.get("status") == "done"
        assert rec.metadata.get("subagent") is True
        assert rec.metadata.get("parent_store_id") == parent.session_id

    # Follow-up run updates status via update_session_metadata without losing metadata or title.
    exec_mod._persist_child_session_turns(
        tmp_path,
        cfg,
        session_id="ses_sub_status_1",
        is_followup=True,
        role="explore",
        profile_name="fast-9b",
        model_id="Qwopus3.5-9B-Coder-GGUF-Q6_K",
        parent_session_id="gui-default",
        brief="Second check",
        reply="cancelled",
        status="stopped",
    )

    with session_store.SessionStore(tmp_path, read_only=True) as store:
        rec2 = store.get_session("ses_sub_status_1")
        assert rec2 is not None
        assert rec2.title == orig_title
        assert rec2.metadata.get("status") == "stopped"
        assert rec2.metadata.get("subagent") is True
        assert rec2.metadata.get("parent_store_id") == parent.session_id
        assert len(store.lineage("ses_sub_status_1")) == 4


# ------------------------------------ 3. GUI core persistence & live lookup --

def test_normalize_session_status_mappings():
    assert core.normalize_session_status("running") == "running"
    assert core.normalize_session_status("waiting_subagent") == "waiting_subagent"
    assert core.normalize_session_status("waiting_permission") == "waiting_permission"
    assert core.normalize_session_status("waiting_review") == "waiting_review"
    assert core.normalize_session_status("paused_rate_limit") == "paused_rate_limit"
    assert core.normalize_session_status("done") == "done"
    assert core.normalize_session_status("complete") == "done"
    assert core.normalize_session_status("completed") == "done"
    assert core.normalize_session_status("success") == "done"
    assert core.normalize_session_status("stopped") == "stopped"
    assert core.normalize_session_status("cancelled") == "stopped"
    assert core.normalize_session_status("canceled") == "stopped"
    assert core.normalize_session_status("failed") == "failed"
    assert core.normalize_session_status("error") == "failed"
    assert core.normalize_session_status("idle") == "idle"
    assert core.normalize_session_status("") == "idle"
    assert core.normalize_session_status(None) == "idle"
    assert core.normalize_session_status("something_unknown") == "idle"


def test_state_persists_last_status_across_job_lifecycle(tmp_path):
    st = core.State(session_id="gui-status-life", load_global_threads=False)
    st.cfg = config_mod.Config()
    st.set_root(tmp_path)
    st.add_message("user", "Run status lifecycle test")
    sid = st.active_thread_store_id
    assert sid.startswith("ses_")

    def _stored_status() -> str:
        with session_store.SessionStore(tmp_path, read_only=True) as store:
            rec = store.get_session(sid)
            assert rec is not None
            return str(rec.metadata.get("last_status") or "")

    # 1. Start -> running; clean end -> done.
    job = st.begin_job("task", "Clean run")
    assert job is not None
    assert _stored_status() == "running"
    st.end_job(job)
    assert _stored_status() == "done"

    # 2. Failed run -> failed.
    job = st.begin_job("task", "Fail run")
    assert job is not None
    assert _stored_status() == "running"
    st.end_job(job, error="boom")
    assert _stored_status() == "failed"

    # 3. Cancelled run -> stopped.
    job = st.begin_job("task", "Stop run")
    assert job is not None
    job.cancelled = True
    st.end_job(job)
    assert _stored_status() == "stopped"

    # 4. Force-ended cancelled run -> stopped.
    job = st.begin_job("task", "Force stop run")
    assert job is not None
    job.cancelled = True
    assert st.force_end_cancelled_job(job, "force stop") is True
    assert _stored_status() == "stopped"

    # 5. Rate-limit pause -> paused_rate_limit, survives blocked end_job.
    job = st.begin_job("task", "Rate limited run")
    assert job is not None
    st.set_rate_limit({"provider": "openai", "reset_at": time.time() + 60})
    assert _stored_status() == "paused_rate_limit"
    assert st.attention_state() == "paused_rate_limit"
    job.terminal_status = "blocked"
    st.end_job(job, error="Rate limited")
    assert _stored_status() == "paused_rate_limit"
    st.clear_rate_limit()
    assert _stored_status() == "stopped"


def test_registry_live_status_for_session_covers_all_active_states(tmp_path):
    st = core.REGISTRY.create_session(session_id="gui-live-status-tab", root=tmp_path)
    try:
        st.add_message("user", "Live status probe")
        sid = st.active_thread_store_id
        assert sid.startswith("ses_")
        assert core.REGISTRY.live_status_for_session(sid) == ""

        job = st.begin_job("task", "Active job")
        assert job is not None
        assert core.REGISTRY.live_status_for_session(sid) == "running"

        # Active subagent transitions live status to waiting_subagent.
        for active_st in ("running", "starting", "swapping", "pending"):
            job.subagents = [{"session_id": "ses_child_live", "status": active_st, "ok": None}]
            assert core.REGISTRY.live_status_for_session(sid) == "waiting_subagent"
            assert core.REGISTRY.live_status_for_session("ses_child_live") == "running"

        # Subagent with ok=None (even if status blank) still reports waiting_subagent.
        job.subagents = [{"session_id": "ses_child_live", "status": "", "ok": None}]
        assert core.REGISTRY.live_status_for_session(sid) == "waiting_subagent"

        # Once subagents settle, status returns to running.
        job.subagents = [{"session_id": "ses_child_live", "status": "done", "ok": True}]
        assert core.REGISTRY.live_status_for_session(sid) == "running"
        assert core.REGISTRY.live_status_for_session("ses_child_live") == ""

        # Waiting permission / review / rate limit take precedence.
        st.pending_permission = {"id": "perm-1", "category": "shell"}
        assert core.REGISTRY.live_status_for_session(sid) == "waiting_permission"
        st.pending_permission = None

        rv = core.Review(1, "review task", [], lambda: (True, "ok"))
        st.review = rv
        assert core.REGISTRY.live_status_for_session(sid) == "waiting_review"
        st.review = None

        st.set_rate_limit({"provider": "anthropic", "reset_at": time.time() + 30})
        assert core.REGISTRY.live_status_for_session(sid) == "paused_rate_limit"
        st.clear_rate_limit()

        st.end_job(job)
        # Settled tab returns "" so SessionStore persisted last_status is authoritative.
        assert core.REGISTRY.live_status_for_session(sid) == ""
    finally:
        core.REGISTRY.remove("gui-live-status-tab")


# ------------------------------------ 4. /api/sessions & search routes -------

def test_sessions_routes_attach_live_and_persisted_normalized_status(tmp_path, monkeypatch):
    with session_store.SessionStore(tmp_path) as store:
        s_done = store.create_session(
            title="Completed work", mode="gui", metadata={"last_status": "completed"}
        )
        s_stopped = store.create_session(
            title="Cancelled work", mode="gui", metadata={"last_status": "cancelled"}
        )
        s_failed = store.create_session(
            title="Errored work", mode="gui", metadata={"last_status": "error"}
        )
        s_idle = store.create_session(
            title="Untouched work", mode="gui", metadata={}
        )
        s_sub = store.create_session(
            title="[sub-01 · explore] check",
            mode="task",
            metadata={
                "subagent": True,
                "parent_store_id": s_done.session_id,
                "role": "explore",
                "status": "done",
            },
        )
        for s, txt in (
            (s_done, "status_needle_alpha"),
            (s_stopped, "status_needle_alpha"),
            (s_failed, "status_needle_alpha"),
            (s_idle, "status_needle_alpha"),
            (s_sub, "status_needle_alpha"),
        ):
            store.append_turn(s.session_id, "user", txt)

    monkeypatch.setattr(gui_server, "_project_root", lambda: tmp_path)

    # Also mount a live tab running s_idle with an active subagent -> live overrides persisted!
    live_tab = core.REGISTRY.create_session(session_id="gui-route-live", root=tmp_path)
    try:
        with live_tab.lock:
            live_tab.threads[live_tab.thread_id]["session_store_id"] = s_idle.session_id
        job = live_tab.begin_job("task", "Live route test")
        assert job is not None
        job.subagents = [{"session_id": "ses_sub_active", "status": "running", "ok": None}]

        code, body = gui_server._sessions_route("GET", "/api/sessions", {}, None)
        assert code == 200 and body["ok"] is True
        by_id = {r["session_id"]: r for r in body["sessions"]}
        assert by_id[s_done.session_id]["status"] == "done"
        assert by_id[s_stopped.session_id]["status"] == "stopped"
        assert by_id[s_failed.session_id]["status"] == "failed"
        assert by_id[s_sub.session_id]["status"] == "done"
        # Live waiting_subagent overrides persisted status!
        assert by_id[s_idle.session_id]["status"] == "waiting_subagent"

        # Same check on GET /api/sessions/search.
        code_s, s_body = gui_server._sessions_route(
            "GET", "/api/sessions/search", {"q": ["status_needle_alpha"]}, None
        )
        assert code_s == 200 and s_body["ok"] is True
        hits_by_id = {h["session_id"]: h for h in s_body["hits"]}
        assert hits_by_id[s_done.session_id]["status"] == "done"
        assert hits_by_id[s_stopped.session_id]["status"] == "stopped"
        assert hits_by_id[s_failed.session_id]["status"] == "failed"
        assert hits_by_id[s_sub.session_id]["status"] == "done"
        assert hits_by_id[s_idle.session_id]["status"] == "waiting_subagent"

        live_tab.end_job(job)
    finally:
        core.REGISTRY.remove("gui-route-live")


# ------------------------------------ 5. Frontend JS + 7-locale parity -------

_STATUS_KEYS = (
    "gui.session.status_running",
    "gui.session.status_waiting_subagent",
    "gui.session.status_waiting_permission",
    "gui.session.status_waiting_review",
    "gui.session.status_paused_rate_limit",
    "gui.session.status_done",
    "gui.session.status_stopped",
    "gui.session.status_failed",
    "gui.session.status_idle",
)


def test_sessions_js_and_all_7_locales_define_status_indicators():
    js = (STATIC / "views" / "sessions.js").read_text(encoding="utf-8")
    for token in (
        "sessionStatusMeta",
        "sess-status ",
        "st-running",
        "st-waiting_subagent",
        "st-waiting",
        "st-done",
        "st-stopped",
        "st-failed",
        "st-idle",
        "title=${st.label}",
        "aria-label=${st.label}",
        *_STATUS_KEYS,
    ):
        assert token in js, token

    for code in ("en", "es", "fr", "de", "pt-br", "ja", "zh"):
        data = json.loads((LOCALES / f"{code}.json").read_text(encoding="utf-8"))
        for key in _STATUS_KEYS:
            val = data.get(key)
            assert isinstance(val, str) and val.strip(), (code, key)


@requires_pw
def test_playwright_session_status_glyphs_and_tooltips(gui, tmp_path):
    from playwright.sync_api import sync_playwright

    proj = tmp_path / "proj_status_ind"
    proj.mkdir(parents=True, exist_ok=True)
    (proj / "app.py").write_text("x = 1\n", encoding="utf-8")
    st, _ = gui.post("/api/settings/setup", {
        "base_url": "http://127.0.0.1:1234/v1",
        "model": "local-model",
        "vram_gb": "8",
    })
    assert st == 200
    core.STATE.set_root(proj)
    core.STATE.index_meta = {"indexed": True, "files": 1, "chunks": 1, "time": time.time()}

    with session_store.SessionStore(proj) as store:
        parent = store.create_session(
            title="Done parent",
            mode="gui",
            metadata={"gui_tab_id": "gui-default", "last_status": "done"},
        )
        store.append_turn(parent.session_id, "user", "done parent turn")

        failed = store.create_session(
            title="Failed parent",
            mode="gui",
            metadata={"gui_tab_id": "gui-default", "last_status": "failed"},
        )
        store.append_turn(failed.session_id, "user", "failed parent turn")

        sub = store.create_session(
            title="[sub-01 · explore] sub check",
            mode="task",
            metadata={
                "subagent": True,
                "parent_store_id": parent.session_id,
                "role": "explore",
                "subagent_seq": 1,
                "status": "stopped",
            },
        )
        store.append_turn(sub.session_id, "user", "unique_sub_status_9113")

    errors: list[str] = []
    url = f"http://127.0.0.1:{gui.port}/"
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1360, "height": 900})
            page.on("pageerror", lambda err: errors.append(f"pageerror: {err}"))
            page.on(
                "console",
                lambda msg: errors.append(f"console: {msg.text}")
                if msg.type == "error"
                else None,
            )
            page.goto(url, wait_until="domcontentloaded")
            page.wait_for_function(
                "() => window.PDC && window.PDC.S && window.PDC.S.statusLoaded",
                timeout=8000,
            )
            page.locator("#sessionsToggle").click()
            page.wait_for_selector("#sessionSide .sess-status.st-done", state="visible", timeout=5000)

            done_badge = page.locator("#sessionSide .sess-status.st-done").first
            assert (done_badge.text_content() or "").strip() == "✓"
            assert done_badge.get_attribute("title") == "Complete"
            assert done_badge.get_attribute("aria-label") == "Complete"

            fail_badge = page.locator("#sessionSide .sess-status.st-failed").first
            assert (fail_badge.text_content() or "").strip() == "✕"
            assert fail_badge.get_attribute("title") == "Failed"
            assert fail_badge.get_attribute("aria-label") == "Failed"

            # Expand nested subagent -> stopped glyph & tooltip visible.
            page.locator("#sessionSide .sess-sub-toggle").click()
            page.wait_for_selector(
                "#sessionSide .sess-children .sess-status.st-stopped",
                state="visible",
                timeout=5000,
            )
            sub_badge = page.locator("#sessionSide .sess-children .sess-status.st-stopped").first
            assert (sub_badge.text_content() or "").strip() == "■"
            assert sub_badge.get_attribute("title") == "Stopped"
            assert sub_badge.get_attribute("aria-label") == "Stopped"

            page.close()
        finally:
            browser.close()
    assert errors == [], errors
