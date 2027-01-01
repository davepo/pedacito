"""WP-91103A Slice 4C: GUI tab reorder/close and honest nested subagent cards.

Covers (against the Slice 4A backend and Slice 4B frontend already in tree):
1. `POST /api/gui/sessions/close` with `replace: true` -- including the
   default/first tab -- and the fresh-empty replacement tab contract.
2. `POST /api/gui/sessions/reorder` + `SessionRegistry.tab_order/reorder/
   close_tab` + `core.tab_order_path()` persistence across a reload.
3. The subagent card lifecycle on the parent `Job` (start/step/finish fields,
   `end_job` settlement, `normalize_subagent_status` vocabulary) and the rule
   that a child is NEVER promoted to a top-level GUI tab.
4. Static contracts of the Slice 4B frontend markers (sessions.js / app.js /
   agents.js / chat.js).
5. 7-locale parity for the 29 WP-91103A keys.
6. Playwright/CDP end-to-end checks (skipped cleanly without Chromium).
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from pedacito import domcheck  # noqa: E402
from pedacito.gui import core  # noqa: E402

# ruff: noqa: F811
from test_gui import gui  # noqa: F401, E402  (the shared server fixture)

ROOT = Path(__file__).resolve().parents[1]
LOCALES = ROOT / "pedacito" / "locales"
STATIC = ROOT / "pedacito" / "gui" / "static"

_HAS_PW = domcheck.available()[0]
requires_pw = pytest.mark.skipif(
    not _HAS_PW, reason="Playwright + Chromium not installed"
)

LOCALE_CODES = ("de", "en", "es", "fr", "ja", "pt-br", "zh")

WP91103A_KEYS = (
    "gui.session.close_last_hint",
    "gui.session.move_left",
    "gui.session.move_right",
    "gui.session.reorder_hint",
    "gui.session.branch",
    "gui.session.updated",
    "gui.session.actions",
    "gui.session.fresh_tab",
    "gui.subagent.card_title",
    "gui.subagent.expand",
    "gui.subagent.collapse",
    "gui.subagent.role",
    "gui.subagent.profile",
    "gui.subagent.model",
    "gui.subagent.branch",
    "gui.subagent.activity",
    "gui.subagent.turns",
    "gui.subagent.elapsed",
    "gui.subagent.tokens",
    "gui.subagent.cost",
    "gui.subagent.status_running",
    "gui.subagent.status_done",
    "gui.subagent.status_failed",
    "gui.subagent.status_interrupted",
    "gui.subagent.retry",
    "gui.subagent.inspect",
    "gui.subagent.popout",
    "gui.subagent.cancel",
    "gui.subagent.none_yet",
)


@pytest.fixture
def hermetic_tab_order(tmp_path, monkeypatch):
    """Keep the persisted tab order inside tmp_path and leave no stray tabs.

    `core.tab_order_path()` is a user-state path; hermetic tests monkeypatch
    it to a tmp file and restore the registry (drop every non-default tab) in
    `finally`-style teardown.
    """
    order_file = tmp_path / "gui_tab_order.json"
    monkeypatch.setattr(core, "tab_order_path", lambda: order_file)
    yield order_file
    for sid in core.REGISTRY.list_ids():
        if sid != core.REGISTRY.default_id:
            core.REGISTRY.remove(sid)


def _new_tab(gui, title=""):  # noqa: F811
    status, body = gui.post("/api/gui/sessions/new", {"title": title})
    assert status == 200 and body["ok"], body
    return body["session_id"]


def _remove_tabs(*sids):
    for sid in sids:
        if core.REGISTRY.get(sid, create=False) is not None:
            core.REGISTRY.remove(sid)


def _clear_child_records(*child_ids):
    """Drop daemon child records this test seeded (module-global state)."""
    from pedacito.gui.routes import jobs as jobs_routes
    with jobs_routes._CHILD_LOCK:
        for cid in child_ids:
            jobs_routes._CHILD_RECORDS.pop(cid, None)
            jobs_routes._CHILD_CANCEL_EVENTS.pop(cid, None)
            jobs_routes._CHILD_CANCELLED_IDS.discard(cid)


# --------------------------------------------------------------------------- #
# 1-3. POST /api/gui/sessions/close with `replace: true`
# --------------------------------------------------------------------------- #


def test_close_default_first_tab_with_replace_creates_fresh_empty_tab(
    gui, hermetic_tab_order  # noqa: F811
):
    default_id = core.REGISTRY.default_id
    assert default_id == "gui-default"

    status, body = gui.post(
        "/api/gui/sessions/close",
        {"session_id": default_id, "replace": True})
    assert status == 200 and body["ok"] is True
    assert body["fresh"] is True
    fresh = body["fresh_session_id"]
    assert isinstance(fresh, str) and fresh
    assert body["active_session_id"] == fresh
    assert body["tab_order"] == [fresh]
    assert [row["session_id"] for row in body["sessions"]] == [fresh]

    # The fresh tab is permanently active, visible and really EMPTY.
    st = core.REGISTRY.get(fresh)
    assert st is not None
    assert st.messages == []
    assert core.REGISTRY.active_id() == fresh
    assert core.REGISTRY.tab_order() == [fresh]
    status, state = gui.get("/api/state")
    assert status == 200
    assert state["messages"] == []

    # Closing the replacement again yields another fresh empty tab: the
    # last-tab close loop is stable and never orphans the shell.
    status, body2 = gui.post(
        "/api/gui/sessions/close",
        {"session_id": fresh, "replace": True})
    assert status == 200 and body2["ok"] is True
    assert body2["fresh"] is True
    assert body2["active_session_id"] == body2["fresh_session_id"]
    assert core.REGISTRY.get(body2["fresh_session_id"]).messages == []


def test_close_last_remaining_tab_creates_fresh_tab(
    gui, hermetic_tab_order  # noqa: F811
):
    default_id = core.REGISTRY.default_id
    sid = _new_tab(gui, "Second")
    try:
        assert core.REGISTRY.tab_order() == [default_id, sid]
        # Closing the secondary tab leaves the default: no fresh replacement.
        status, body = gui.post(
            "/api/gui/sessions/close", {"session_id": sid, "replace": True})
        assert status == 200 and body["ok"] is True
        assert body["fresh"] is False
        assert body["tab_order"] == [default_id]

        # Closing the LAST remaining tab (with replace) answers a fresh empty
        # replacement tab and keeps exactly one visible tab.
        status, body = gui.post(
            "/api/gui/sessions/close",
            {"session_id": default_id, "replace": True})
        assert status == 200 and body["ok"] is True
        assert body["fresh"] is True
        fresh = body["fresh_session_id"]
        assert fresh == default_id
        assert body["active_session_id"] == fresh
        assert body["tab_order"] == [fresh]
        assert [row["session_id"] for row in body["sessions"]] == [fresh]
        assert core.REGISTRY.get(fresh).messages == []
    finally:
        _remove_tabs(sid)


def test_close_without_replace_keeps_default_refusal(
    gui, hermetic_tab_order  # noqa: F811
):
    status, body = gui.post(
        "/api/gui/sessions/close", {"session_id": core.REGISTRY.default_id})
    assert status == 400 and body["ok"] is False

    status, body = gui.post("/api/gui/sessions/close", {})
    assert status == 400 and body["ok"] is False

    status, body = gui.post("/api/gui/sessions/close", {"session_id": "nope"})
    assert status == 404 and body["ok"] is False

    # The default tab survived every refusal and stays routable.
    assert core.REGISTRY.get(core.REGISTRY.default_id) is not None


# --------------------------------------------------------------------------- #
# 4-5. POST /api/gui/sessions/reorder + persistence
# --------------------------------------------------------------------------- #


def test_reorder_persists_across_reload_and_route_roundtrip(
    gui, hermetic_tab_order  # noqa: F811
):
    default_id = core.REGISTRY.default_id
    ids = [_new_tab(gui, f"Tab {i + 1}") for i in range(3)]
    try:
        order = [ids[2], default_id, ids[0], ids[1]]
        status, body = gui.post("/api/gui/sessions/reorder", {"order": order})
        assert status == 200 and body["ok"] is True
        assert body["tab_order"] == order
        assert [row["session_id"] for row in body["sessions"]] == order
        assert core.REGISTRY.tab_order() == order
        assert [row["session_id"] for row in core.REGISTRY.list_summaries()
                ] == order
        # GET /api/gui/sessions follows the persisted order as well.
        status, body = gui.get("/api/gui/sessions")
        assert status == 200 and body["tab_order"] == order

        # A non-list `order` is refused and changes nothing.
        status, body = gui.post("/api/gui/sessions/reorder", {"order": "nope"})
        assert status == 400 and body["ok"] is False
        assert body.get("detail")
        assert core.REGISTRY.tab_order() == order

        # The order survives a reload: it is persisted under tab_order_path().
        assert hermetic_tab_order.is_file()
        assert core.load_tab_order() == order
        reloaded = core.SessionRegistry()
        try:
            # A fresh registry keeps its own default tab first and reads the
            # same persisted order from the file.
            assert reloaded.default_id == default_id
            assert core.load_tab_order() == order
        finally:
            try:
                reloaded.get(reloaded.default_id).bus.close()
            except Exception:
                pass
    finally:
        _remove_tabs(*ids)


def test_reorder_ignores_unknown_ids_and_keeps_missing_ones(
    gui, hermetic_tab_order  # noqa: F811
):
    default_id = core.REGISTRY.default_id
    sid_a = _new_tab(gui, "A")
    sid_b = _new_tab(gui, "B")
    try:
        assert core.REGISTRY.tab_order() == [default_id, sid_a, sid_b]

        # Unknown ids are dropped; missing known ids keep their previous
        # relative order after the ones that were named.
        result = core.REGISTRY.reorder([sid_b, "ghost-tab"])
        assert result == [sid_b, default_id, sid_a]
        assert core.REGISTRY.tab_order() == [sid_b, default_id, sid_a]

        status, body = gui.post(
            "/api/gui/sessions/reorder", {"order": [sid_a, "ghost"]})
        assert status == 200 and body["ok"] is True
        assert body["tab_order"] == [sid_a, sid_b, default_id]

        # Duplicates collapse instead of duplicating a tab.
        assert core.REGISTRY.reorder([sid_b, sid_b]) == \
            [sid_b, sid_a, default_id]
        assert len(set(core.REGISTRY.tab_order())) == len(
            core.REGISTRY.tab_order())
    finally:
        _remove_tabs(sid_a, sid_b)


# --------------------------------------------------------------------------- #
# 6-8. Subagent card fields on the parent Job + status vocabulary
# --------------------------------------------------------------------------- #


def test_subagent_step_and_finish_update_card_fields_honestly(
    hermetic_tab_order,
):
    st = core.REGISTRY.create_session(session_id="tab-91103a-sub")
    try:
        job = st.begin_job("ask", "q")
        assert job is not None
        try:
            # The Slice 4A card ledger is `State._record_subagent_event` --
            # `note_event` folds subagent events into it, but the WP-9109
            # daemon-ingest hook (routes/jobs._install_delegation_hooks,
            # installed at import) intercepts subagent kinds once the GUI
            # routes are loaded, so the ledger is exercised directly here for
            # the strict field contract and through the live `note_event`
            # path below for the verdict the UI actually folds in.
            st._record_subagent_event("subagent_start", {
                "child_id": "card_a", "role": "general",
                "task": "inspect module", "profile": "p", "model": "m",
                "parent_session_id": st.session_id,
                "worktree_branch": "wt/card_a", "status": "running",
            })
            st._record_subagent_event("subagent_step", {
                "child_id": "card_a", "step_index": 2,
                "action": "read", "summary": "read app.py",
                "tokens_in": 400, "tokens_out": 50, "cost_usd": 0.002,
            })
            card = job.subagents[0]
            assert card["status"] == "running"
            assert card["activity"] == "read read app.py"
            assert card["branch"] == "wt/card_a"
            assert card["parent_session_id"] == st.session_id

            st._record_subagent_event("subagent_finished", {
                "child_id": "card_a", "status": "done",
            })
            card = job.subagents[0]
            assert card["status"] == "done"
            assert card["ok"] is True
            assert card["activity"] == ""
            assert card["turns"] >= 1
            assert card["tokens"] > 0
            assert card["cost_usd"] > 0.0

            # An interrupted child reports interrupted -- never "done", and
            # never ok=True without an explicit done verdict.
            st._record_subagent_event("subagent_start", {
                "child_id": "card_b", "status": "running"})
            st._record_subagent_event("subagent_finished", {
                "child_id": "card_b", "status": "interrupted"})
            card_b = job.subagents[1]
            assert card_b["status"] == "interrupted"
            assert card_b["ok"] is False

            # The live note_event path (daemon ingest hook active in any GUI
            # test process) stays honest on the done verdict too.
            st.note_event("subagent_start", {
                "child_id": "card_c", "status": "running"})
            st.note_event("subagent_finished", {
                "child_id": "card_c", "status": "done", "ok": True})
            card_c = next(c for c in job.subagents
                          if c.get("child_id") == "card_c")
            assert card_c["status"] == "done"
            assert card_c["ok"] is True
        finally:
            st.end_job(job)
    finally:
        _remove_tabs("tab-91103a-sub")
        _clear_child_records("card_a", "card_b", "card_c")


def test_parent_end_job_settles_running_subagents(hermetic_tab_order):
    st = core.REGISTRY.create_session(session_id="tab-91103a-settle")
    try:
        # A plain end (no error, not cancelled) settles the still-running card
        # to a terminal verdict -- never left "running" with a live Cancel.
        # `State.end_job` passes "interrupted" for a cancelled job and
        # "failed" otherwise, so the honest contract here is: terminal,
        # not running, ok False, and a visible error reason.
        job = st.begin_job("ask", "q")
        assert job is not None
        st.note_event("subagent_start", {
            "child_id": "live_child", "status": "running"})
        assert job.subagents[0]["status"] == "running"
        st.end_job(job)
        card = job.subagents[0]
        assert card["status"] in core.SUBAGENT_TERMINAL_STATUSES
        assert card["status"] != "running"
        assert card["ok"] is False
        assert str(card.get("error") or "").strip()
        assert card["activity"] == ""

        # A cancelled job reports "interrupted" (honestly, not "failed").
        job2 = st.begin_job("ask", "q2")
        assert job2 is not None
        job2.cancelled = True
        st.note_event("subagent_start", {
            "child_id": "live_child2", "status": "running"})
        st.end_job(job2)
        card2 = job2.subagents[0]
        assert card2["status"] == "interrupted"
        assert card2["ok"] is False
        assert str(card2.get("error") or "").strip()

        # A child that already finished keeps its own terminal verdict.
        job3 = st.begin_job("ask", "q3")
        assert job3 is not None
        st.note_event("subagent_start", {
            "child_id": "done_child", "status": "running"})
        st.note_event("subagent_finished", {
            "child_id": "done_child", "status": "done", "ok": True})
        st.end_job(job3, error="boom")
        card3 = job3.subagents[0]
        assert card3["status"] == "done"
        assert card3["ok"] is True
    finally:
        _remove_tabs("tab-91103a-settle")
        _clear_child_records("live_child", "live_child2", "done_child")


def test_normalize_subagent_status_vocabulary():
    assert core.SUBAGENT_TERMINAL_STATUSES == frozenset(
        {"done", "failed", "interrupted", "cancelled"})

    # The harness event kinds map onto the card vocabulary.
    assert core.normalize_subagent_status("subagent_failed", {"status": "x"}) \
        == "failed"
    assert core.normalize_subagent_status("subagent_finished",
                                          {"status": "done"}) == "done"
    assert core.normalize_subagent_status("subagent_finished",
                                          {"status": "ok"}) == "done"
    assert core.normalize_subagent_status("subagent_finished",
                                          {"status": "error"}) == "failed"
    assert core.normalize_subagent_status("subagent_finished",
                                          {"status": "timeout"}) == "failed"
    assert core.normalize_subagent_status("subagent_finished",
                                          {"status": "stopped"}) == "cancelled"
    assert core.normalize_subagent_status("subagent_finished",
                                          {"cancelled": True}) == "interrupted"
    assert core.normalize_subagent_status("subagent_finished",
                                          {"interrupted": True}) == "interrupted"
    assert core.normalize_subagent_status("subagent_finished",
                                          {"ok": False}) == "failed"
    assert core.normalize_subagent_status("subagent_finished", {}) == "done"

    # Start/step events stay live unless they name a terminal status.
    assert core.normalize_subagent_status("subagent_start", {}) == "running"
    assert core.normalize_subagent_status("subagent_step",
                                          {"status": "running"}) == "running"
    assert core.normalize_subagent_status("subagent_step",
                                          {"status": "failed"}) == "failed"


# --------------------------------------------------------------------------- #
# 9. A subagent child is never promoted to a top-level GUI tab
# --------------------------------------------------------------------------- #


def test_no_subagent_promotes_a_top_level_tab(hermetic_tab_order):
    st = core.REGISTRY.create_session(session_id="tab-91103a-nopromo")
    try:
        before = core.REGISTRY.tab_order()
        job = st.begin_job("ask", "q")
        assert job is not None
        try:
            for cid in ("child_x", "child_y"):
                st.note_event("subagent_start", {
                    "child_id": cid, "status": "running"})
                st.note_event("subagent_step", {
                    "child_id": cid, "step_index": 1,
                    "action": "read", "summary": "scan"})
                st.note_event("subagent_finished", {
                    "child_id": cid, "status": "done", "ok": True})
        finally:
            st.end_job(job)

        ids = {row["session_id"] for row in core.REGISTRY.list_summaries()}
        assert "child_x" not in ids and "child_y" not in ids
        assert not any(s.startswith("child_") for s in ids)
        # The visible tab count is unchanged by the whole child lifecycle.
        assert core.REGISTRY.tab_order() == before
    finally:
        _remove_tabs("tab-91103a-nopromo")
        _clear_child_records("child_x", "child_y")


# --------------------------------------------------------------------------- #
# 10. Static contracts of the Slice 4B frontend
# --------------------------------------------------------------------------- #


def test_sessions_js_close_reorder_and_drag_contract():
    js = (STATIC / "views" / "sessions.js").read_text(encoding="utf-8")
    # Every close POST carries `replace: true` (the fresh-tab contract).
    assert "PDC.api('/api/gui/sessions/close', { session_id: sid, " \
           "replace: true })" in js
    assert "sess-tab-close" in js
    assert "sess-tab-move-left" in js
    assert "sess-tab-move-right" in js
    # Drag reorder handlers on every tab.
    for token in ("draggable=", "onDragStart", "onDragOver", "onDrop",
                  "onDragEnd", "tabOrderAfterDrop"):
        assert token in js, token
    # The default-tab branch of closeGuiSession no longer silently guards the
    # close: it explains itself with the `gui.session.close_last_hint` toast
    # and the real close POST (replace: true) is server-authoritative.
    close_fn = js[js.index("function closeGuiSession"):]
    close_fn = close_fn[:close_fn.index("\nconst ATTN_LABELS")]
    assert "GUI_DEFAULT_SESSION" in close_fn
    assert "gui.session.close_last_hint" in close_fn
    assert "replace: true" in close_fn


def test_app_js_tab_order_persistence_contract():
    js = (STATIC / "app.js").read_text(encoding="utf-8")
    assert "pdc_gui_tab_order_v1" in js
    assert "'/api/gui/sessions/reorder'" in js
    assert "applyTabOrder" in js
    assert "reorderGuiTabs" in js


def test_subagent_cards_live_in_the_job_not_the_tab_list():
    agents_js = (STATIC / "views" / "agents.js").read_text(encoding="utf-8")
    chat_js = (STATIC / "views" / "chat.js").read_text(encoding="utf-8")
    # The card markup lives in agents.js and is rendered by the chat tree.
    assert "subagent-card" in agents_js
    assert "subagent-cancel-btn" in agents_js
    assert "SubagentCard" in chat_js
    assert "gui.subagent.none_yet" in chat_js
    # A subagent child is never pushed into the top-level GUI tab list.
    assert "guiSessions" not in agents_js
    assert "guiSessions" not in chat_js


# --------------------------------------------------------------------------- #
# 11. Locale parity for the 29 WP-91103A keys
# --------------------------------------------------------------------------- #


def test_wp91103a_locale_keys_exist_and_all_seven_files_parity():
    assert len(WP91103A_KEYS) == 29
    key_sets = {}
    for code in LOCALE_CODES:
        data = json.loads(
            (LOCALES / f"{code}.json").read_text(encoding="utf-8"))
        key_sets[code] = set(data)
        for key in WP91103A_KEYS:
            val = data.get(key)
            assert isinstance(val, str) and val.strip(), (code, key)
    en = key_sets["en"]
    for code in LOCALE_CODES:
        assert key_sets[code] == en, {
            "missing": sorted(en - key_sets[code]),
            "extra": sorted(key_sets[code] - en),
        }


# --------------------------------------------------------------------------- #
# 12. Playwright / CDP end-to-end (skipped without Chromium)
# --------------------------------------------------------------------------- #


def _open_page(browser, url, errors):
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


def _dom_tab_order(page):
    return page.eval_on_selector_all(
        "#sessionTabs .sess-tab",
        "els => els.map(el => el.getAttribute('data-session-id'))")


def _launch_chromium(pw):
    """Headless Chromium, or a clean skip when the browser cannot start.

    `domcheck.available()` only proves the binary is present; sandboxes can
    still refuse to execute it (EACCES), which must skip -- never error.
    """
    try:
        return pw.chromium.launch(headless=True)
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"Chromium unavailable in this environment: {exc}")


@requires_pw
def test_playwright_close_first_tab_and_reorder_persists_across_reload(
    gui, hermetic_tab_order  # noqa: F811
):
    from playwright.sync_api import sync_playwright

    default_id = core.REGISTRY.default_id
    sid_b = _new_tab(gui, "Tab B")
    sid_c = _new_tab(gui, "Tab C")
    try:
        errors: list[str] = []
        url = f"http://127.0.0.1:{gui.port}/"
        with sync_playwright() as p:
            browser = _launch_chromium(p)
            try:
                page = _open_page(browser, url, errors)
                page.wait_for_selector("#sessionTabs .sess-tab",
                                        timeout=8000)
                assert page.locator("#sessionTabs .sess-tab").count() == 3
                assert _dom_tab_order(page) == [default_id, sid_b, sid_c]

                # Move the first tab right with its visible button ...
                page.locator(
                    f"#sessionTabs .sess-tab"
                    f"[data-session-id='{default_id}'] "
                    f".sess-tab-move-right").click()
                page.wait_for_function(
                    "() => Array.from("
                    "document.querySelectorAll('#sessionTabs .sess-tab'))"
                    ".map(el => el.getAttribute('data-session-id'))"
                    f".join(',') === '{sid_b},{default_id},{sid_c}'",
                    timeout=8000)

                # ... and the server-persisted order survives a reload.
                page.reload(wait_until="domcontentloaded")
                page.wait_for_function(
                    "() => window.PDC && window.PDC.S "
                    "&& window.PDC.S.statusLoaded", timeout=8000)
                page.wait_for_selector("#sessionTabs .sess-tab",
                                        timeout=8000)
                assert _dom_tab_order(page) == [sid_b, default_id, sid_c]

                # Close the first (secondary) tab via its visible close
                # button; the shell keeps working tabs behind it.
                page.locator(
                    f"#sessionTabs .sess-tab"
                    f"[data-session-id='{sid_b}'] "
                    f".sess-tab-close").click()
                page.wait_for_function(
                    "() => !document.querySelector("
                    f"'#sessionTabs .sess-tab[data-session-id=\"{sid_b}\"]')",
                    timeout=8000)
                assert _dom_tab_order(page) == [default_id, sid_c]

                # The remaining active tab is fresh: its transcript is empty.
                assert page.locator(
                    f"#sessionTabs .sess-tab.on"
                    f"[data-session-id='{sid_c}']").count() == 1
                status, state = gui.get(f"/api/state?session_id={sid_c}")
                assert status == 200
                assert state["messages"] == []

                # The main tab never silently closes: its close button keeps
                # it open (the close_last_hint explains why).
                page.locator(
                    f"#sessionTabs .sess-tab"
                    f"[data-session-id='{default_id}'] "
                    f".sess-tab-close").click()
                page.wait_for_timeout(300)
                assert _dom_tab_order(page) == [default_id, sid_c]
                page.close()
            finally:
                browser.close()
        assert errors == [], errors
    finally:
        _remove_tabs(sid_b, sid_c)


@requires_pw
def test_playwright_nested_subagent_cards_zero_stray_tabs(
    gui, hermetic_tab_order  # noqa: F811
):
    from playwright.sync_api import sync_playwright

    tabs_before = core.REGISTRY.tab_order()
    job = core.STATE.begin_job("ask", "delegated run")
    assert job is not None
    try:
        for cid in ("card_pw_1", "card_pw_2"):
            core.STATE.note_event("subagent_start", {
                "event": "subagent_start",
                "child_id": cid, "role": "general",
                "brief": "Inspect " + cid,
                "model": "Qwen3-27B", "status": "running",
            })
            core.STATE.note_event("subagent_step", {
                "event": "subagent_step",
                "child_id": cid, "step_index": 1,
                "action": "read", "summary": "read app.py",
                "tokens_in": 100, "tokens_out": 10,
            })

        errors: list[str] = []
        url = f"http://127.0.0.1:{gui.port}/"
        with sync_playwright() as p:
            browser = _launch_chromium(p)
            try:
                page = _open_page(browser, url, errors)
                page.wait_for_selector(
                    "#liveInlineCard .subagent-card", timeout=8000)
                assert page.locator(
                    "#liveInlineCard .subagent-card").count() == 2

                # Zero stray top-level tabs: children are nested cards only.
                assert page.locator(
                    "#sessionTabs .sess-tab").count() == len(tabs_before)

                # A running card shows the live activity, the elapsed clock
                # and a Cancel action.
                card = page.locator(
                    "#liveInlineCard .subagent-card"
                    "[data-child-id='card_pw_1']")
                assert card.get_attribute("data-status") == "running"
                assert card.locator(".subagent-cancel-btn").count() == 1
                assert card.locator(".subagent-card-elapsed").count() == 1
                card.locator(".subagent-card-toggle").click()
                body_txt = card.locator(".subagent-card-body").inner_text()
                assert "read app.py" in body_txt

                # Settle both children: no card keeps a running badge and no
                # Cancel action remains.
                for cid in ("card_pw_1", "card_pw_2"):
                    core.STATE.note_event("subagent_finished", {
                        "event": "subagent_finished",
                        "child_id": cid, "status": "done", "ok": True,
                    })
                page.wait_for_function(
                    "() => document.querySelectorAll("
                    "'#liveInlineCard .subagent-card"
                    "[data-status=\"running\"]').length === 0",
                    timeout=8000)
                page.wait_for_function(
                    "() => document.querySelectorAll("
                    "'#liveInlineCard .subagent-cancel-btn')"
                    ".length === 0", timeout=8000)
                statuses = page.eval_on_selector_all(
                    "#liveInlineCard .subagent-card",
                    "els => els.map(el => el.getAttribute('data-status'))")
                assert statuses == ["done", "done"]

                # And the tab bar is still untouched by the whole run.
                assert page.locator(
                    "#sessionTabs .sess-tab").count() == len(tabs_before)
                page.close()
            finally:
                browser.close()
        assert errors == [], errors
    finally:
        core.STATE.end_job(job)
        _clear_child_records("card_pw_1", "card_pw_2")
