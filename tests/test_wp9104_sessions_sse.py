"""WP-9104 (Task 4D): Sessions Open/Fork/Delete Reconciliation, Archived Filter &
Pagination >100, Edit vs Resend, SSE Recovery, RT.sessionEpoch Stamping,
LiveStreamDrawer Stick-to-Bottom, and Campaign/Agents Poller Hygiene.
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from pedacito import domcheck, session_store  # noqa: E402
from pedacito.gui import core  # noqa: E402
from pedacito.gui.routes import sessions as sessions_routes  # noqa: E402

# ruff: noqa: F811
from test_gui import gui as _shared_gui  # noqa: F401, E402

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "pedacito" / "gui" / "static"

_HAS_PW = domcheck.available()[0]
requires_pw = pytest.mark.skipif(
    not _HAS_PW, reason="Playwright + Chromium not installed"
)


@pytest.fixture
def gui(_shared_gui):  # noqa: F811
    return _shared_gui


def _setup_project(gui, proj: Path) -> None:
    proj.mkdir(parents=True, exist_ok=True)
    (proj / "hello.py").write_text("print('hi')\n", encoding="utf-8")
    st, _ = gui.post("/api/settings/setup", {
        "base_url": "http://127.0.0.1:1234/v1",
        "model": "local-model",
        "vram_gb": "8",
    })
    assert st == 200
    core.STATE.set_root(proj)
    core.STATE.index_meta = {"indexed": True, "files": 1, "chunks": 1, "time": time.time()}


def _open_page(browser, url: str, errors: list[str]):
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
    return page


# --------------------------------------------------------------------------- #
# 1. Backend: Open, Fork at exact turn, Delete reconciliation, Concurrent job #
# --------------------------------------------------------------------------- #

def test_open_preserves_existing_thread_and_durable_turn_ids(tmp_path):
    with session_store.SessionStore(tmp_path) as store:
        s1 = store.create_session(title="Session One", mode="gui")
        t1 = store.append_turn(s1.session_id, "user", "Prompt One")
        t2 = store.append_turn(s1.session_id, "assistant", "Reply One")
        s2 = store.create_session(title="Session Two", mode="gui")
        t3 = store.append_turn(s2.session_id, "user", "Prompt Two")

    st = core.State(load_global_threads=False)
    st.set_root(tmp_path)
    st.add_message("user", "Local unsaved prompt")
    st.add_message("assistant", "Local reply")
    orig_tid = st.thread_id
    orig_msgs = [m["text"] for m in st.messages]

    # Opening s1 opens into a fresh thread and preserves the old thread.
    res1 = st.import_session_turns(s1.session_id)
    assert res1["ok"] is True
    assert res1["thread_id"] != orig_tid
    assert [m["text"] for m in st.messages] == ["Prompt One", "Reply One"]
    assert [m["turn_id"] for m in st.messages] == [t1.turn_id, t2.turn_id]
    assert [m["text"] for m in st.threads[orig_tid]["messages"]] == orig_msgs

    # Opening s2 opens into its own fresh thread, preserving s1's thread too.
    s1_tid = st.thread_id
    res2 = st.import_session_turns(s2.session_id)
    assert res2["ok"] is True
    assert res2["thread_id"] not in (orig_tid, s1_tid)
    assert [m["text"] for m in st.messages] == ["Prompt Two"]
    assert [m["turn_id"] for m in st.messages] == [t3.turn_id]

    # Re-opening s1 reuses s1's matching thread without duplicating.
    res1_again = st.import_session_turns(s1.session_id)
    assert res1_again["ok"] is True
    assert res1_again["thread_id"] == s1_tid
    assert [m["text"] for m in st.messages] == ["Prompt One", "Reply One"]


def test_save_abc_fork_at_b_append_d_reopen_and_export(tmp_path):
    st = core.State(load_global_threads=False)
    st.set_root(tmp_path)
    core.STATE.root = tmp_path
    try:
        # Save A / B / C in GUI thread (mirrored to SessionStore with durable turn IDs).
        m_a = st.add_message("user", "A prompt")
        m_b = st.add_message("assistant", "B answer")
        m_c = st.add_message("user", "C follow-up")
        tid_orig = st.thread_id
        sid = st.threads[tid_orig]["session_store_id"]
        assert sid
        turn_ids = [m.get("turn_id") for m in st.messages]
        assert all(turn_ids)
        b_turn_id = turn_ids[1]

        # Open sid into core.STATE so fork refreshes visible branch & model context.
        open_res = core.STATE.import_session_turns(sid)
        assert open_res["ok"] is True
        tid_state_orig = core.STATE.thread_id

        # Fork at exact turn B via route.
        code, fork_body = sessions_routes._sessions_route(
            "POST", f"/api/sessions/{sid}/fork", {},
            {"branch": "fork-at-b", "from_turn": b_turn_id},
        )
        assert code == 200 and fork_body["ok"] is True
        assert fork_body["branch"] == "fork-at-b"
        assert fork_body["fork_turn_id"] == b_turn_id
        assert fork_body["head_turn_id"] == b_turn_id
        assert fork_body.get("reopened") is True

        # Visible branch on STATE now has A/B (not C) and old thread is preserved!
        assert [m["text"] for m in core.STATE.messages] == ["A prompt", "B answer"]
        assert [m["text"] for m in core.STATE.threads[tid_state_orig]["messages"]] == [
            "A prompt", "B answer", "C follow-up",
        ]

        # Append D on the fork.
        core.STATE.add_message("user", "D on fork")
        assert [m["text"] for m in core.STATE.messages] == [
            "A prompt", "B answer", "D on fork",
        ]

        # Verify SessionStore branches: A/B/D on fork, A/B/C on main, no duplication.
        with session_store.SessionStore(tmp_path, read_only=True) as store:
            fork_lineage = store.lineage(sid, branch_name="fork-at-b")
            main_lineage = store.lineage(sid, branch_name="main")
            assert [t.content for t in fork_lineage] == ["A prompt", "B answer", "D on fork"]
            assert [t.content for t in main_lineage] == ["A prompt", "B answer", "C follow-up"]

        # Export both branches & reopen original.
        code_f, exp_fork = sessions_routes._sessions_route(
            "GET", f"/api/sessions/{sid}/export",
            {"format": ["json"], "branch": ["fork-at-b"]}, None,
        )
        assert code_f == 200
        fork_turns = json.loads(exp_fork["content"])["turns"]
        assert [t["content"] for t in fork_turns] == ["A prompt", "B answer", "D on fork"]

        code_m, exp_main = sessions_routes._sessions_route(
            "GET", f"/api/sessions/{sid}/export",
            {"format": ["json"], "branch": ["main"]}, None,
        )
        assert code_m == 200
        main_turns = json.loads(exp_main["content"])["turns"]
        assert [t["content"] for t in main_turns] == ["A prompt", "B answer", "C follow-up"]

        # Reopen main branch and confirm no duplication.
        reopen_main = core.STATE.import_session_turns(sid, branch="main")
        assert reopen_main["ok"] is True
        assert [m["text"] for m in core.STATE.messages] == [
            "A prompt", "B answer", "C follow-up",
        ]
    finally:
        core.STATE.root = None
        core.STATE.threads.clear()


def test_open_blocks_conflicting_live_job_and_stream_stays_in_source_thread(tmp_path):
    with session_store.SessionStore(tmp_path) as store:
        other = store.create_session(title="Other", mode="gui")
        store.append_turn(other.session_id, "user", "Other turn")

    st = core.State(load_global_threads=False)
    st.set_root(tmp_path)
    st.add_message("user", "Active prompt")
    src_tid = st.thread_id
    job = st.begin_job("task", "live stream")
    assert job is not None
    try:
        stream_msg = st.add_message("stream", "chunk 1", job=job.id)
        blocked = st.import_session_turns(other.session_id)
        assert blocked["ok"] is False
        assert blocked.get("busy") is True
        # Source thread & live stream remain completely intact.
        assert st.thread_id == src_tid
        st.append_message(stream_msg["id"], " chunk 2")
        assert st.message_text(stream_msg["id"]) == "chunk 1 chunk 2"
    finally:
        st.end_job(job)


def test_delete_reconciles_linked_gui_json_and_never_resurrects(tmp_path):
    # Create a mirrored conversation via GUI State and verify JSON + DB exist.
    st = core.State(load_global_threads=False)
    st.set_root(tmp_path)
    st.add_message("user", "Secret doomed question")
    st.add_message("assistant", "Secret doomed answer")
    tid = st.thread_id
    sid = st.threads[tid]["session_store_id"]
    thread_json = core.threads_dir(tmp_path) / f"{tid}.json"
    assert thread_json.exists()

    # Also register a second conversation in SessionStore so we can switch/verify survival.
    with session_store.SessionStore(tmp_path) as store:
        keep_sess = store.create_session(title="Keep me", mode="gui")
        store.append_turn(keep_sess.session_id, "user", "Keep this turn")

    # Delete the mirrored conversation via /api/sessions/<sid>/delete.
    core.STATE.root = tmp_path
    try:
        code, body = sessions_routes._sessions_route(
            "POST", f"/api/sessions/{sid}/delete", {}, {},
        )
        assert code == 200 and body["ok"] is True
        assert tid in body["removed_threads"]
        assert not thread_json.exists()

        # Even if the stale State tries to save/mirror again, it MUST NOT resurrect!
        st.save_active_thread(force=True)
        st._mirror_to_session_store()

        with session_store.SessionStore(tmp_path, read_only=True) as store:
            assert store.get_session(sid) is None
            assert [s.session_id for s in store.list_sessions(include_archived=True)] == [
                keep_sess.session_id
            ]

        # Simulate full GUI restart: fresh State opening tmp_path sees ZERO trace.
        restarted = core.State(load_global_threads=False)
        restarted.set_root(tmp_path)
        assert tid not in restarted.threads
        assert all(
            m.get("text") != "Secret doomed question"
            for r in restarted.threads.values()
            for m in r.get("messages", [])
        )
        with session_store.SessionStore(tmp_path, read_only=True) as store:
            assert store.get_session(sid) is None
    finally:
        core.STATE.root = None
        core.STATE.threads.clear()


def test_delete_thread_view_preserves_saved_store_history(tmp_path):
    st = core.State(load_global_threads=False)
    st.set_root(tmp_path)
    st.add_message("user", "Saved history turn")
    tid = st.thread_id
    sid = st.threads[tid]["session_store_id"]
    assert st.delete_thread(tid) is True
    assert not (core.threads_dir(tmp_path) / f"{tid}.json").exists()
    with session_store.SessionStore(tmp_path, read_only=True) as store:
        assert store.get_session(sid) is not None


# --------------------------------------------------------------------------- #
# 2. Backend: Archived filter & pagination beyond 100                         #
# --------------------------------------------------------------------------- #

def test_sessions_route_archived_filter_and_pagination_beyond_100(tmp_path, monkeypatch):
    from pedacito.gui import server as gui_server

    with session_store.SessionStore(tmp_path) as store:
        created = []
        for i in range(125):
            rec = store.create_session(title=f"Sess {i:03d}", mode="chat")
            store.append_turn(rec.session_id, "user", f"needle topic {i:03d}")
            if i % 5 == 0:
                store.set_archived(rec.session_id, True)
            created.append(rec.session_id)

    monkeypatch.setattr(gui_server, "_project_root", lambda: tmp_path)

    # Default archived=0 returns 100 active sessions, total=100, has_more=False when limit=100.
    code, body = gui_server._sessions_route("GET", "/api/sessions", {}, None)
    assert code == 200 and body["total"] == 100 and len(body["sessions"]) == 100
    assert all(not s["archived"] for s in body["sessions"])

    # archived=only returns ONLY the 25 archived sessions!
    code, arch_only = gui_server._sessions_route(
        "GET", "/api/sessions", {"archived": ["only"], "limit": ["50"]}, None,
    )
    assert code == 200
    assert arch_only["total"] == 25
    assert len(arch_only["sessions"]) == 25
    assert all(s["archived"] for s in arch_only["sessions"])

    # archived=1 + pagination beyond 100: page 1 (0..50), page 2 (50..100), page 3 (100..125).
    code1, p1 = gui_server._sessions_route(
        "GET", "/api/sessions", {"archived": ["1"], "limit": ["50"], "offset": ["0"]}, None,
    )
    code2, p2 = gui_server._sessions_route(
        "GET", "/api/sessions", {"archived": ["1"], "limit": ["50"], "offset": ["50"]}, None,
    )
    code3, p3 = gui_server._sessions_route(
        "GET", "/api/sessions", {"archived": ["1"], "limit": ["50"], "offset": ["100"]}, None,
    )
    assert code1 == code2 == code3 == 200
    assert p1["total"] == 125 and p1["has_more"] is True and len(p1["sessions"]) == 50
    assert p2["has_more"] is True and len(p2["sessions"]) == 50
    assert p3["has_more"] is False and len(p3["sessions"]) == 25
    ids = [s["session_id"] for s in (p1["sessions"] + p2["sessions"] + p3["sessions"])]
    assert len(set(ids)) == 125

    # Search with archived=only finds archived hits.
    code_s, s_body = gui_server._sessions_route(
        "GET", "/api/sessions/search",
        {"q": ["needle"], "archived": ["only"], "limit": ["50"]}, None,
    )
    assert code_s == 200
    assert len(s_body["hits"]) == 25
    assert all(h["archived"] for h in s_body["hits"])


# --------------------------------------------------------------------------- #
# 3. Playwright E2E: Archived/Unarchive, Pagination >100, Retry, Edit/Resend, #
#    Fork at Turn, SSE Reconnect, sessionEpoch, Stick-to-Bottom, Pollers      #
# --------------------------------------------------------------------------- #

@requires_pw
def test_playwright_sessions_archive_search_unarchive_pagination_and_retry(gui, tmp_path):
    from playwright.sync_api import sync_playwright

    proj = tmp_path / "proj_sess_ui"
    _setup_project(gui, proj)

    with session_store.SessionStore(proj) as store:
        target = store.create_session(title="Archive Target", mode="chat")
        store.append_turn(target.session_id, "user", "unique_archive_token hello")
        store.set_archived(target.session_id, True)
        for i in range(115):
            r = store.create_session(title=f"Active Item {i:03d}", mode="chat")
            store.append_turn(r.session_id, "user", f"active prompt {i:03d}")

    errors: list[str] = []
    url = f"http://127.0.0.1:{gui.port}/"
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = _open_page(browser, url, errors)

            # Open Sessions sidebar -> shows first 50 active sessions + Load more.
            page.locator("#sessionsToggle").click()
            page.wait_for_selector("#sessionSide .sess-row", state="visible", timeout=5000)
            assert page.locator("#sessionSide .sess-row").count() == 50
            page.locator("#sessionLoadMore").click()
            page.wait_for_function(
                "() => document.querySelectorAll('#sessionSide .sess-row').length === 100",
                timeout=5000,
            )
            page.locator("#sessionLoadMore").click()
            page.wait_for_function(
                "() => document.querySelectorAll('#sessionSide .sess-row').length === 115",
                timeout=5000,
            )

            # Switch to Archived filter -> Target appears even after reload!
            page.locator('#sessionArchivedFilter button[data-archived-filter="only"]').click()
            page.wait_for_function(
                "() => Array.from(document.querySelectorAll('#sessionSide .sess-row-name')).some(e => e.textContent.includes('Archive Target'))",
                timeout=5000,
            )

            # Reload page, reopen sidebar, switch to Archived, simulate failed search -> Retry!
            page.reload(wait_until="domcontentloaded")
            page.wait_for_function(
                "() => window.PDC && window.PDC.S && window.PDC.S.statusLoaded",
                timeout=8000,
            )
            page.locator("#sessionsToggle").click()
            page.locator('#sessionArchivedFilter button[data-archived-filter="only"]').click()
            page.wait_for_selector("#sessionSide .sess-row", state="visible", timeout=5000)

            fail_once = {"fail": True}

            def _route_search(route):
                if fail_once["fail"]:
                    fail_once["fail"] = False
                    route.abort("failed")
                else:
                    route.continue_()

            page.route("**/api/sessions/search**", _route_search)
            page.locator("#sessionSearch").fill("unique_archive_token")
            page.wait_for_selector("#sessionError #sessionRetryBtn", state="visible", timeout=5000)
            page.locator("#sessionRetryBtn").click()
            page.wait_for_function(
                "() => document.querySelector('#sessionSide .sess-row-name') && document.querySelector('#sessionSide .sess-row-name').textContent.includes('Archive Target')",
                timeout=5000,
            )
            page.unroute("**/api/sessions/search**")
            errors[:] = [e for e in errors if "ERR_FAILED" not in e]

            # Unarchive -> disappears from Archived filter and appears in Active list.
            page.locator("#sessionSide .sess-row", has_text="Archive Target").locator("button", has_text="Unarchive").click()
            page.wait_for_selector("#sessionEmpty", state="visible", timeout=5000)
            page.locator('#sessionArchivedFilter button[data-archived-filter="0"]').click()
            page.locator("#sessionSearch").fill("")
            page.wait_for_function(
                "() => Array.from(document.querySelectorAll('#sessionSide .sess-row-name')).some(e => e.textContent.includes('Archive Target'))",
                timeout=5000,
            )
            page.close()
        finally:
            browser.close()
    assert errors == [], errors


@requires_pw
def test_playwright_edit_vs_resend_and_fork_unavailable_reason(gui, tmp_path):
    from playwright.sync_api import sync_playwright

    proj = tmp_path / "proj_msg_actions"
    _setup_project(gui, proj)
    # Add user message (mirrored -> has turn_id), assistant message, and unmirrored system message.
    core.STATE.add_message("user", "Original user prompt")
    core.STATE.add_message("assistant", "Assistant reply text")
    core.STATE.add_message("system", "Local system notice")

    errors: list[str] = []
    url = f"http://127.0.0.1:{gui.port}/"
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = _open_page(browser, url, errors)

            # Put an unsent draft in the composer first.
            page.evaluate("""() => {
                const ta = document.getElementById('input');
                ta.value = 'Unsent draft text';
                window.PDC.S.drafts[window.PDC.S.mode] = 'Unsent draft text';
            }""")

            # Open in-thread search via #inThreadSearch ('t' matches all 3 messages).
            page.locator("#inThreadSearch").fill("t")
            page.wait_for_selector("#messages.searching .search-hit", state="visible", timeout=5000)

            hits = page.locator("#messages.searching .search-hit")
            user_hit = hits.nth(0)
            asst_hit = hits.nth(1)
            sys_hit = hits.nth(2)

            # Resend is restricted to user prompts ONLY.
            assert user_hit.locator(".msg-resend-btn").count() == 1
            assert asst_hit.locator(".msg-resend-btn").count() == 0
            assert sys_hit.locator(".msg-resend-btn").count() == 0

            # System message has no turn_id -> Fork button is disabled with an explicit reason!
            sys_fork = sys_hit.locator(".msg-fork-btn")
            assert sys_fork.is_disabled() is True
            assert sys_fork.get_attribute("data-fork-reason")

            # Edit on a nonempty unsent draft opens confirmation; cancelling protects the draft!
            user_hit.locator(".msg-edit-btn").click()
            page.wait_for_selector(".overlay .modal", state="visible", timeout=5000)
            page.locator(".overlay .modal button", has_text="Cancel").click()
            assert page.evaluate("() => document.getElementById('input').value") == "Unsent draft text"

            # Edit again and confirm -> replaces draft with copy (without sending).
            user_hit.locator(".msg-edit-btn").click()
            page.wait_for_selector(".overlay .modal", state="visible", timeout=5000)
            page.locator(".overlay .modal button", has_text="Replace draft").click()
            assert page.evaluate("() => document.getElementById('input').value") == "Original user prompt"

            # Put new unsent draft, then click Resend -> sends via /api/chat WITHOUT overwriting draft!
            page.evaluate("""() => {
                const ta = document.getElementById('input');
                ta.value = 'Keep my draft safe';
                window.PDC.S.drafts[window.PDC.S.mode] = 'Keep my draft safe';
            }""")
            sent_bodies = []

            def _capture_chat(route):
                sent_bodies.append(route.request.post_data_json)
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps({"ok": True, "job": 999}),
                )

            page.route("**/api/chat", _capture_chat)
            # Re-open search view to click Resend
            page.locator("#inThreadSearch").fill("t")
            page.wait_for_selector("#messages.searching .msg-resend-btn", state="visible", timeout=5000)
            page.locator("#messages.searching .msg-resend-btn").first.click()
            page.wait_for_function(
                "() => !window.PDC.S.search.q", timeout=5000,
            )
            # Wait briefly for async securityPreflight + /api/chat POST
            page.wait_for_timeout(300)
            assert len(sent_bodies) == 1
            assert sent_bodies[0]["prompt"] == "Original user prompt"
            assert page.evaluate("() => document.getElementById('input').value") == "Keep my draft safe"
            page.unroute("**/api/chat")

            # renameThread in-place must NOT clear S.msgs!
            msg_count_before = page.evaluate("() => window.PDC.S.msgs.length")
            assert msg_count_before >= 3
            page.locator("#renameThreadBtn").click()
            page.wait_for_selector(".overlay .modal input", state="visible", timeout=5000)
            page.locator(".overlay .modal input").fill("Renamed In Place")
            page.locator(".overlay .modal button.primary").click()
            page.wait_for_function(
                "() => window.PDC.S.status && window.PDC.S.status.thread_title === 'Renamed In Place'",
                timeout=5000,
            )
            assert page.evaluate("() => window.PDC.S.msgs.length") == msg_count_before
            page.close()
        finally:
            browser.close()
    assert errors == [], errors


@requires_pw
def test_playwright_sse_reconnect_backoff_full_recovery_and_session_epoch(gui, tmp_path):
    from playwright.sync_api import sync_playwright

    proj = tmp_path / "proj_sse"
    _setup_project(gui, proj)
    core.STATE.add_message("user", "Initial message")

    errors: list[str] = []
    url = f"http://127.0.0.1:{gui.port}/"
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1360, "height": 900})
            page.on("pageerror", lambda err: errors.append(f"pageerror: {err}"))

            # 1. Transient /api/snapshot failure -> exponential-backoff retry -> succeeds!
            snap_calls = {"n": 0}

            def _flaky_snapshot(route):
                snap_calls["n"] += 1
                if snap_calls["n"] == 1:
                    route.fulfill(status=503, content_type="application/json", body='{"ok":false}')
                else:
                    route.continue_()

            page.route("**/api/snapshot", _flaky_snapshot)
            page.goto(url, wait_until="domcontentloaded")
            page.wait_for_function(
                "() => window.PDC && window.PDC.S && window.PDC.S.statusLoaded",
                timeout=8000,
            )
            assert snap_calls["n"] >= 2
            page.unroute("**/api/snapshot")

            # 2. EventSource.CLOSED (readyState === 2) auto-reconnect + online / visibilitychange + onopen refreshState()!
            reconnect_snaps = {"n": 0}
            events_fail = {"once": True}

            def _count_snapshot(route):
                reconnect_snaps["n"] += 1
                route.continue_()

            def _events_closed_once(route):
                if events_fail["once"]:
                    events_fail["once"] = False
                    route.fulfill(status=500, content_type="text/plain", body="sse down")
                else:
                    route.continue_()

            page.route("**/api/snapshot", _count_snapshot)
            page.route("**/events**", _events_closed_once)
            # Trigger online after marking connLost to open a fresh EventSource that hits 500 -> EventSource.CLOSED (2),
            # then auto-reconnects via backoff timer -> loadSnapshot -> connect -> onopen clears connLost!
            page.evaluate("""() => {
                window.PDC.S.connLost = true;
                window.dispatchEvent(new Event('online'));
            }""")
            page.wait_for_function(
                "() => window.PDC.S.connLost === false",
                timeout=6000,
            )
            assert events_fail["once"] is False
            assert reconnect_snaps["n"] >= 2
            page.unroute("**/events**")
            # Trigger visibilitychange recovery as well.
            page.evaluate("""() => {
                Object.defineProperty(document, 'hidden', { configurable: true, get: () => false });
                document.dispatchEvent(new Event('visibilitychange'));
            }""")
            page.wait_for_timeout(200)
            page.unroute("**/api/snapshot")

            # 3. Missed msg_new recovery requests /api/state WITHOUT lite=1 ({full: true})!
            state_urls = []

            def _capture_state(route):
                state_urls.append(route.request.url)
                route.continue_()

            page.route("**/api/state**", _capture_state)
            # Wait for SSE stream to be OPEN (readyState === 1) after reconnect before publishing msg_append.
            page.wait_for_timeout(150)
            # Inject a message directly into backend State without publishing msg_new,
            # then publish msg_append for that unknown id -> browser must fetch /api/state (not lite=1)!
            with core.STATE.lock:
                core.STATE._mid += 1
                hidden_id = core.STATE._mid
                core.STATE.messages.append({
                    "id": hidden_id, "role": "assistant",
                    "text": "Recovered full msg", "time": time.time(),
                })
                core.STATE._msg_revs[hidden_id] = 1
            core.STATE.bus.publish("msg_append", id=hidden_id, text=" delta")
            page.wait_for_function(
                f"() => window.PDC.S.msgs.some(m => m.id === {hidden_id} && m.text.includes('Recovered full msg'))",
                timeout=5000,
            )
            assert any("/api/state" in u and "lite=1" not in u for u in state_urls), state_urls
            page.unroute("**/api/state**")

            # 4. RT.sessionEpoch discards stale tab-scoped fetches (/api/review, /api/files)!
            gate = {"release": False}
            held_routes = []

            def _delay_review(route):
                hdrs = {k.lower(): v for k, v in route.request.headers.items()}
                if not gate["release"] and "x-pedacito-session" not in hdrs:
                    held_routes.append(route)
                else:
                    route.continue_()

            page.route("**/api/review", _delay_review)
            # Trigger loadReview on default tab (epoch 0), which gets held.
            page.evaluate("() => { window.PDC.S.review = null; }")
            page.evaluate("() => { window.dispatchEvent(new Event('focus')); }")
            # Directly invoke loadReview via /api/state trigger or button, or create new tab after fetch starts:
            page.evaluate("""() => {
                window.PDC.api('/api/review').then((j) => {
                    if (j && j.review) window.PDC.S.review = j.review;
                });
            }""")
            page.wait_for_timeout(150)
            assert len(held_routes) >= 1

            # Create and switch to a new GUI tab (increments RT.sessionEpoch).
            page.locator("#newGuiSession").click()
            page.wait_for_function(
                "() => window.PDC.S.activeSessionId !== 'gui-default'",
                timeout=5000,
            )
            # Release the held Tab 1 response with sentinel review data; Tab 2 must ignore it!
            gate["release"] = True
            for r in held_routes:
                r.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps({"ok": True, "review": {"id": 99999, "task": "STALE_TAB_LEAK", "files": []}}),
                )
            page.wait_for_timeout(200)
            assert page.evaluate("() => window.PDC.S.review && window.PDC.S.review.id") != 99999
            page.unroute("**/api/review")

            # 5. LiveStreamDrawer stick-to-bottom (<40px) respects user scrolling up!
            # Switch back to default tab and start a real backend job + stream events.
            page.locator("#sessionTabs .sess-tab-main").first.click()
            page.wait_for_function(
                "() => window.PDC.S.activeSessionId === 'gui-default'",
                timeout=5000,
            )
            live_job = core.STATE.begin_job("task", "Streaming")
            assert live_job is not None
            try:
                lines_chunk = "\n".join(f"line {i}" for i in range(60))
                live_job.live_content = lines_chunk
                live_job.stream_phase = "content"
                core.STATE.bus.publish("stream", job=live_job.id, phase="content",
                                       delta_content=lines_chunk, tokens=60, tok_per_sec=10.0)
                page.wait_for_selector("#liveStreamDrawer", state="visible", timeout=5000)
                page.locator("#liveStreamDrawer .live-tab", has_text="Live Output").click()
                page.wait_for_timeout(120)

                # Verify initially pinned to bottom, then scroll up (> 40px from bottom).
                scrolled_up_top = page.evaluate("""() => {
                    const el = document.querySelector('#liveStreamDrawer .live-pane');
                    el.style.maxHeight = '100px';
                    el.style.overflow = 'auto';
                    el.scrollTop = 0;
                    el.dispatchEvent(new Event('scroll'));
                    return el.scrollTop;
                }""")
                assert scrolled_up_top == 0

                # Publish more streaming tokens -> scrollTop MUST NOT snap back to bottom!
                more_chunk = "\nmore line 61\nmore line 62\nmore line 63"
                live_job.live_content += more_chunk
                core.STATE.bus.publish("stream", job=live_job.id, phase="content",
                                       delta_content=more_chunk, tokens=65, tok_per_sec=12.0)
                page.wait_for_function(
                    "() => { const p = document.querySelector('#liveStreamDrawer .live-pane'); return p && p.textContent.includes('more line 63'); }",
                    timeout=5000,
                )
                page.wait_for_timeout(100)
                after_top = page.evaluate("() => document.querySelector('#liveStreamDrawer .live-pane').scrollTop")
                assert after_top == 0

                # Now scroll back within <40px of bottom and stream again -> auto-scrolls to bottom!
                page.evaluate("""() => {
                    const el = document.querySelector('#liveStreamDrawer .live-pane');
                    el.scrollTop = el.scrollHeight - el.clientHeight - 10;
                    el.dispatchEvent(new Event('scroll'));
                }""")
                tail_chunk = "\nmore line 64\nmore line 65"
                live_job.live_content += tail_chunk
                core.STATE.bus.publish("stream", job=live_job.id, phase="content",
                                       delta_content=tail_chunk, tokens=70, tok_per_sec=12.0)
                page.wait_for_function(
                    "() => { const p = document.querySelector('#liveStreamDrawer .live-pane'); return p && p.textContent.includes('more line 65'); }",
                    timeout=5000,
                )
                page.wait_for_timeout(100)
                pinned = page.evaluate("""() => {
                    const el = document.querySelector('#liveStreamDrawer .live-pane');
                    return (el.scrollHeight - el.scrollTop - el.clientHeight) < 40;
                }""")
                assert pinned is True
            finally:
                core.STATE.end_job(live_job)
            page.close()
        finally:
            browser.close()
    assert errors == [], errors


@requires_pw
def test_playwright_campaign_dom_diff_preserves_scroll_selection_and_pauses_hidden(gui, tmp_path):
    from playwright.sync_api import sync_playwright

    proj = tmp_path / "proj_campaign"
    _setup_project(gui, proj)

    payload_v1 = {
        "ok": True,
        "campaign": {
            "campaign_id": "cmp_1", "status": "running", "is_git": True,
            "current_branch": "feature/test", "use_worktrees": True,
            "planner_profile": "default", "goal": "Test DOM diffing",
            "approved": True,
        },
        "budget": {"elapsed_seconds": 10.0, "max_minutes": 10, "cost_usd": 0.01, "max_cost": 1.0, "tokens_in": 100, "tokens_out": 50},
        "work_packages": [
            {"wp_id": f"WP-{i}", "status": "running" if i == 1 else "pending", "title": f"Work package {i}"}
            for i in range(1, 16)
        ],
        "leases": {"active": [], "waiters": []},
    }

    errors: list[str] = []
    url = f"http://127.0.0.1:{gui.port}/"
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = _open_page(browser, url, errors)
            list_calls = {"n": 0}

            def _mock_list(route):
                list_calls["n"] += 1
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps({"ok": True, "campaigns": [{"campaign_id": "cmp_1", "status": "running", "goal": "Test DOM diffing"}]}),
                )

            def _mock_detail(route):
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(payload_v1),
                )

            page.route("**/api/campaign/list", _mock_list)
            page.route("**/api/campaign/detail**", _mock_detail)
            page.wait_for_function(
                "() => window.PDC && typeof window.PDC.CampaignCockpit === 'function'",
                timeout=10000,
            )

            page.evaluate("""() => {
                const host = document.createElement('div');
                host.id = 'testCampaignHost';
                host.style.cssText = 'position:fixed;top:0;left:0;width:500px;height:260px;overflow:auto;z-index:9999;background:#111;';
                document.body.appendChild(host);
                window.__cmpInst = window.PDC.CampaignCockpit(host);
            }""")
            page.wait_for_selector("#testCampaignHost .campaign-wp", state="visible", timeout=15000)

            # Select WP-2 and scroll container down.
            page.locator('#testCampaignHost .campaign-wp[data-wp="WP-2"] .campaign-wp-head').click()
            page.wait_for_selector("#testCampaignHost .campaign-panel.selected", state="visible", timeout=10000)
            page.evaluate("""() => {
                const host = document.getElementById('testCampaignHost');
                host.scrollTop = 180;
                window.__wp5Node = host.querySelector('.campaign-wp[data-wp="WP-5"]');
            }""")

            # Update WP-1 status and reload -> WP-5 DOM node identity, WP-2 selection, and scrollTop MUST survive!
            payload_v1["work_packages"][0]["status"] = "completed"
            page.evaluate("() => window.__cmpInst.reload(false)")
            page.wait_for_function(
                "() => document.querySelector('#testCampaignHost .campaign-wp[data-wp=\"WP-1\"] .campaign-badge')?.dataset?.status === 'completed'",
                timeout=10000,
            )

            preserved = page.evaluate("""() => {
                const host = document.getElementById('testCampaignHost');
                return {
                    scrollTop: host.scrollTop,
                    selectedPreserved: !!host.querySelector('.campaign-wp[data-wp="WP-2"].on'),
                    panelOpen: !!host.querySelector('.campaign-panel.selected'),
                    sameWp5Node: host.querySelector('.campaign-wp[data-wp="WP-5"]') === window.__wp5Node,
                    wp1Done: host.querySelector('.campaign-wp[data-wp="WP-1"] .campaign-badge').dataset.status,
                };
            }""")
            assert preserved["scrollTop"] == 180
            assert preserved["selectedPreserved"] is True
            assert preserved["panelOpen"] is True
            assert preserved["sameWp5Node"] is True
            assert preserved["wp1Done"] == "completed"

            # When document.hidden is true, pollers pause!
            before_hidden = list_calls["n"]
            page.evaluate("""() => {
                Object.defineProperty(document, 'hidden', { configurable: true, get: () => true });
                window.__cmpInst.reload(false);
            }""")
            page.wait_for_timeout(100)
            assert list_calls["n"] == before_hidden

            page.evaluate("() => window.__cmpInst.destroy()")
            page.unroute("**/api/campaign/list")
            page.unroute("**/api/campaign/detail**")
            page.close()
        finally:
            browser.close()
    assert errors == [], errors


@requires_pw
def test_playwright_fork_from_selected_turn_and_agents_poller_hygiene(gui, tmp_path):
    from playwright.sync_api import sync_playwright

    proj = tmp_path / "proj_fork_e2e"
    _setup_project(gui, proj)
    core.STATE.add_message("user", "Turn A prompt")
    core.STATE.add_message("assistant", "Turn B answer")
    core.STATE.add_message("user", "Turn C follow-up")
    sid = core.STATE.threads[core.STATE.thread_id]["session_store_id"]

    errors: list[str] = []
    url = f"http://127.0.0.1:{gui.port}/"
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = _open_page(browser, url, errors)

            # Open in-thread search -> click "Fork from here" on Turn B!
            page.locator("#inThreadSearch").fill("Turn")
            page.wait_for_selector("#messages.searching .search-hit", state="visible", timeout=5000)
            turn_b_fork = page.locator("#messages.searching .search-hit").nth(1).locator(".msg-fork-btn")
            assert turn_b_fork.is_disabled() is False
            turn_b_fork.click()

            # Visible messages refresh to Turn A and Turn B (without Turn C)!
            page.wait_for_function(
                "() => window.PDC.S.msgs.length === 2 && window.PDC.S.msgs.every(m => !m.text.includes('Turn C'))",
                timeout=5000,
            )
            with session_store.SessionStore(proj, read_only=True) as store:
                sess = store.get_session(sid)
                assert sess is not None and sess.active_branch != "main"
                assert [t.content for t in store.lineage(sid)] == ["Turn A prompt", "Turn B answer"]
                assert [t.content for t in store.lineage(sid, branch_name="main")] == [
                    "Turn A prompt", "Turn B answer", "Turn C follow-up",
                ]

            # Verify agentsDialog poller pauses when document.hidden is true and prevents overlapping in-flight polls.
            agent_calls = {"n": 0, "held": []}

            def _hold_agents(route):
                agent_calls["n"] += 1
                agent_calls["held"].append(route)

            page.route("**/api/worktrees", lambda route: route.fulfill(
                status=200, content_type="application/json",
                body='{"ok":true,"worktrees":[],"count":0}',
            ))
            page.route("**/api/agents", _hold_agents)
            page.locator("#agentsBtn").click()
            page.wait_for_selector(".overlay .modal", state="visible", timeout=5000)
            page.wait_for_timeout(150)
            assert agent_calls["n"] == 1
            # While the first /api/agents request is still in-flight, poll interval (3s) or visibilitychange won't stack!
            page.evaluate("""() => {
                Object.defineProperty(document, 'hidden', { configurable: true, get: () => true });
                document.dispatchEvent(new Event('visibilitychange'));
            }""")
            page.wait_for_timeout(100)
            assert agent_calls["n"] == 1
            for r in agent_calls["held"]:
                r.fulfill(status=200, content_type="application/json", body='{"ok":true,"agents":[]}')
            page.unroute("**/api/agents")
            page.unroute("**/api/worktrees")
            page.locator(".overlay .modal button", has_text="Close").click()
            page.close()
        finally:
            browser.close()
    assert errors == [], errors
