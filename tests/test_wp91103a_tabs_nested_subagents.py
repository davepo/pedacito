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
6. Playwright/CDP end-to-end checks (skipped cleanly without Chromium),
   including the P0 repair that the first-run `.overlay.soft` auto-setup modal
   is dismissed before any card/tab interaction, closing the default tab and
   the last remaining tab through the visible close buttons.
7. WP-91103A thinking-level plumbing: `State._record_subagent_event` card
   fields, `routes/jobs` child-record views, subagent scheduler event
   emission (requested vs effective), `task(thinking_level=...)` schema /
   normalization / child-plan application, outcome summaries and the
   SubagentCard thinking-suffix + collapsed live-header rendering.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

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
    # Start from a pristine tab bar: an earlier test in the same serial worker
    # must never leak a secondary tab into these contracts.
    for sid in core.REGISTRY.list_ids():
        if sid != core.REGISTRY.default_id:
            core.REGISTRY.remove(sid)
    core.REGISTRY.tab_order()  # reveals the default again if it was hidden
    core.REGISTRY.activate(core.REGISTRY.default_id)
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
# 9b. WP-91103A thinking-level plumbing: card fields, child views, scheduler
# --------------------------------------------------------------------------- #


def test_subagent_card_preserves_thinking_fields_across_events(
    hermetic_tab_order,
):
    """`State._record_subagent_event` stores thinking_level/effective on the
    job card and field-less follow-up events never erase prior values."""
    st = core.REGISTRY.create_session(session_id="tab-91103a-think")
    try:
        job = st.begin_job("ask", "q")
        assert job is not None
        try:
            st._record_subagent_event("subagent_start", {
                "child_id": "think_a", "role": "general", "model": "m1",
                "status": "running",
                "thinking_level": "high", "thinking_effective": "on",
            })
            card = job.subagents[0]
            assert card["thinking_level"] == "high"
            assert card["thinking_effective"] == "on"

            # A step without thinking fields keeps the recorded values.
            st._record_subagent_event("subagent_step", {
                "child_id": "think_a", "step_index": 1,
                "action": "read", "summary": "scan"})
            card = job.subagents[0]
            assert card["thinking_level"] == "high"
            assert card["thinking_effective"] == "on"

            # The terminal event updates the verdict but preserves both.
            st._record_subagent_event("subagent_finished", {
                "child_id": "think_a", "status": "done"})
            card = job.subagents[0]
            assert card["status"] == "done"
            assert card["thinking_level"] == "high"
            assert card["thinking_effective"] == "on"

            # A card that never saw thinking fields degrades to empty
            # strings (the UI omits the suffix); follow-ups never fabricate
            # a level out of thin air.
            st._record_subagent_event("subagent_start", {
                "child_id": "think_b", "status": "running"})
            card_b = job.subagents[1]
            assert card_b["thinking_level"] == ""
            assert card_b["thinking_effective"] == ""
            st._record_subagent_event("subagent_finished", {
                "child_id": "think_b", "status": "interrupted"})
            assert job.subagents[1]["thinking_level"] == ""
            assert job.subagents[1]["thinking_effective"] == ""
        finally:
            st.end_job(job)
    finally:
        _remove_tabs("tab-91103a-think")
        _clear_child_records("think_a", "think_b")


def test_child_record_views_expose_thinking_fields():
    """`routes/jobs` sanitize + job-view expose the thinking fields, and
    missing fields degrade to empty strings (never KeyError, never invented)."""
    from pedacito.gui.routes import jobs as jobs_routes

    rec = {
        "child_id": "view_c1", "role": "explore", "model": "deepseek-flash",
        "status": "done", "ok": True,
        "thinking_level": "high", "thinking_effective": "on",
    }
    clean = jobs_routes._sanitize_child_record(rec)
    assert clean["thinking_level"] == "high"
    assert clean["thinking_effective"] == "on"
    view = jobs_routes._job_subagent_view(rec)
    assert view["thinking_level"] == "high"
    assert view["thinking_effective"] == "on"

    bare = jobs_routes._sanitize_child_record({"child_id": "view_c2"})
    assert bare["thinking_level"] == ""
    assert bare["thinking_effective"] == ""
    bare_view = jobs_routes._job_subagent_view({"child_id": "view_c3"})
    assert bare_view["thinking_level"] == ""
    assert bare_view["thinking_effective"] == ""


def test_note_event_ingest_carries_thinking_fields_to_job_cards(
    hermetic_tab_order,
):
    """The daemon ingest hook folds thinking fields onto the live Job cards
    (the /api/agents-like view the nested cards render from)."""
    st = core.REGISTRY.create_session(session_id="tab-91103a-ingest")
    try:
        job = st.begin_job("ask", "q")
        assert job is not None
        try:
            st.note_event("subagent_start", {
                "child_id": "ing_c1", "status": "running",
                "model": "deepseek-flash",
                "thinking_level": "high", "thinking_effective": "on"})
            card = next(c for c in job.subagents
                        if c.get("child_id") == "ing_c1")
            assert card["status"] == "running"
            assert card["model"] == "deepseek-flash"
            assert card["thinking_level"] == "high"
            assert card["thinking_effective"] == "on"

            st.note_event("subagent_step", {
                "child_id": "ing_c1", "step_index": 1,
                "action": "read", "summary": "scan",
                "tokens_in": 100, "tokens_out": 5})
            card = next(c for c in job.subagents
                        if c.get("child_id") == "ing_c1")
            assert card["thinking_level"] == "high"
            assert card["thinking_effective"] == "on"
            assert card["turns"] == 1
            assert card["activity"] == "read scan"

            st.note_event("subagent_finished", {
                "child_id": "ing_c1", "status": "done", "ok": True})
            card = next(c for c in job.subagents
                        if c.get("child_id") == "ing_c1")
            assert card["status"] == "done"
            assert card["ok"] is True
            assert card["thinking_level"] == "high"
            assert card["thinking_effective"] == "on"
        finally:
            st.end_job(job)
    finally:
        _remove_tabs("tab-91103a-ingest")
        _clear_child_records("ing_c1")


def test_scheduler_events_carry_requested_and_effective_thinking(
    tmp_path, monkeypatch, hermetic_tab_order  # noqa: F811
):
    """`subagent_start`/`subagent_finished` carry thinking_level (requested)
    and thinking_effective (wire-clamped) computed from the target child cfg.
    A toggle spec collapses the requested "high" onto effective "on", and the
    explicit per-child level never mutates the live parent cfg."""
    from pedacito import session_ctx, subagent, thinking
    from pedacito.config import Config
    from pedacito.llm import thinking_wire

    class FakeBus:
        def __init__(self):
            self.events: list[tuple[str, dict]] = []

        def emit(self, kind, **fields):
            self.events.append((kind, fields))

    cfg = Config()
    cfg.base_url = "http://127.0.0.1:1234/v1"
    cfg.model = "sched-probe-model"
    cfg.allow_subagents = True
    cfg.log_events = False

    # The family DB describes this model as a binary toggle: a requested
    # "high" must clamp onto effective "on" on the wire while the event
    # payload keeps the concrete requested level.
    monkeypatch.setattr(
        thinking_wire, "_resolve_spec",
        lambda cfg: thinking.ThinkingSpec(
            mode="toggle", levels=("off", "on"), default="off"))

    parent = session_ctx.SessionContext(
        root=tmp_path, cfg=cfg, mode="interactive")
    parent.event_bus = FakeBus()
    specs = [
        subagent.SubagentSpec("explore", "q1", ("src/1/**",),
                              thinking_level="high", child_id="sched_c1"),
        subagent.SubagentSpec("explore", "q2", ("src/2/**",),
                              thinking_level="high", child_id="sched_c2"),
    ]

    def runner(ctx, spec):
        return subagent.SubagentOutcome(spec.role, ctx.session_id, True,
                                        f"dig:{spec.brief}", [])

    outcomes = subagent.run_parallel_subagents(parent, specs, runner=runner)
    assert [o.ok for o in outcomes] == [True, True]

    starts = [f for k, f in parent.event_bus.events if k == "subagent_start"]
    finishes = [f for k, f in parent.event_bus.events
                if k == "subagent_finished"]
    assert {f.get("child_id") for f in starts} == {"sched_c1", "sched_c2"}
    assert {f.get("child_id") for f in finishes} == {"sched_c1", "sched_c2"}
    for fields in starts + finishes:
        assert fields.get("thinking_level") == "high", fields
        assert fields.get("thinking_effective") == "on", fields
    # The explicit per-child level never leaks onto the live parent cfg.
    assert getattr(cfg, "thinking_level", "default") == "default"


# --------------------------------------------------------------------------- #
# 9c. task(thinking_level=...) schema / normalization / child-plan application
# --------------------------------------------------------------------------- #


def test_task_schema_exposes_thinking_level_only_when_extended():
    from pedacito.config import Config
    from pedacito.tools import schema as schema_mod

    # The default (non-extended) config stays on the compact single-content
    # schema: zero extra tokens, no thinking_level.
    compact = schema_mod.task_tool_schema(Config(), extended=False)
    props = compact["function"]["parameters"]["properties"]
    assert list(props.keys()) == ["content"]
    assert compact["function"]["parameters"]["required"] == ["content"]
    default_fn = schema_mod.task_tool_schema(Config())
    assert list(default_fn["function"]["parameters"]["properties"].keys()) \
        == ["content"]

    orch_cfg = Config()
    orch_cfg.allow_subagents = True
    ext = schema_mod.task_tool_schema(orch_cfg, extended=True)
    ext_props = ext["function"]["parameters"]["properties"]
    assert "thinking_level" in ext_props
    assert ext_props["thinking_level"]["type"] == "string"
    item_props = ext_props["tasks"]["items"]["properties"]
    assert "thinking_level" in item_props
    assert item_props["thinking_level"]["type"] == "string"
    # Backwards compatibility: thinking_level is optional everywhere.
    assert "thinking_level" not in ext["function"]["parameters"]["required"]


def test_normalize_task_step_args_preserves_thinking_level():
    from pedacito.tools import schema as schema_mod

    # Top-level request preserved (normalized to lower case); per-item
    # override wins; items without their own inherit the top level.
    top = schema_mod.normalize_task_step_args({
        "content": "batch", "thinking_level": "HIGH",
        "tasks": [{"content": "a"},
                  {"content": "b", "thinking_level": "low"}],
    })
    assert top["thinking_level"] == "high"
    assert top["tasks"][0]["thinking_level"] == "high"
    assert top["tasks"][1]["thinking_level"] == "low"

    # String items inherit the top-level request too.
    str_items = schema_mod.normalize_task_step_args({
        "thinking_level": "medium", "tasks": ["inspect a", "inspect b"]})
    assert str_items["thinking_level"] == "medium"
    assert [t["thinking_level"] for t in str_items["tasks"]] == \
        ["medium", "medium"]

    # No request anywhere: the key stays present but empty (never dropped).
    bare = schema_mod.normalize_task_step_args({"content": "plain"})
    assert bare["thinking_level"] == ""
    assert bare["tasks"] == ()


def test_prepare_child_plan_item_applies_and_clamps_thinking(
    tmp_path, monkeypatch
):
    """`task(thinking_level=...)` reaches the derived child cfg through
    apply_profile_effort_alias, clamps to max_thinking_level, never mutates
    the parent cfg, and leaves blank/default requests untouched."""
    from pedacito import thinking
    from pedacito.config import Config
    from pedacito.llm import thinking_wire
    from pedacito.tools import execution

    monkeypatch.setattr(
        thinking_wire, "_resolve_spec",
        lambda cfg: thinking.ThinkingSpec(
            mode="levels", levels=("low", "medium", "high", "xhigh"),
            default="high"))

    def _local_cfg(**kw):
        cfg = Config()
        cfg.base_url = "http://127.0.0.1:1234/v1"
        cfg.model = "plan-probe-model"
        cfg.allow_subagents = True
        cfg.log_events = False
        for key, value in kw.items():
            setattr(cfg, key, value)
        return cfg

    # Positive: an explicit "high" lands on the derived child cfg (cloned,
    # never the live parent) and the effective level stays concrete.
    cfg = _local_cfg()
    prepared, err = execution._prepare_child_plan_item(
        0, cfg, SimpleNamespace(cfg=cfg),
        {"role": "explore", "content": "do work", "thinking_level": "high"},
        parent_policy=None, root=tmp_path)
    assert prepared is not None, err
    assert prepared["base_cfg"] is not cfg
    assert prepared["base_cfg"].thinking_level == "high"
    assert prepared["base_cfg"].reasoning_effort == "high"
    assert getattr(cfg, "thinking_level", "default") == "default"
    assert prepared["thinking_level"] == "high"
    assert prepared["thinking_effective"] == "high"

    # Negative/edge: xhigh clamps down to the configured ceiling.
    cfg2 = _local_cfg(max_thinking_level="high")
    prepared2, err2 = execution._prepare_child_plan_item(
        0, cfg2, SimpleNamespace(cfg=cfg2),
        {"role": "explore", "content": "do work", "thinking_level": "xhigh"},
        parent_policy=None, root=tmp_path)
    assert prepared2 is not None, err2
    assert prepared2["base_cfg"].thinking_level == "high"
    assert getattr(cfg2, "thinking_level", "default") == "default"

    # Blank/default request: no override, no clone, parent untouched.
    cfg3 = _local_cfg()
    prepared3, err3 = execution._prepare_child_plan_item(
        0, cfg3, SimpleNamespace(cfg=cfg3),
        {"role": "explore", "content": "do work"},
        parent_policy=None, root=tmp_path)
    assert prepared3 is not None, err3
    assert prepared3["base_cfg"] is cfg3
    assert getattr(cfg3, "thinking_level", "default") == "default"
    assert prepared3["thinking_level"] == "default"


def test_outcome_summaries_include_thinking_level():
    """`_format_single_outcome`/`_format_batch_outcomes` report the thinking
    level in the task() result summary (effective only when it differs)."""
    from pedacito import subagent
    from pedacito.tools import execution

    base_res = {
        "ok": True, "role": "explore", "digest": "found stuff",
        "session_id": "ses_fmt", "profile": "p", "model": "m",
        "spans": [], "steps_summary": "", "error": "",
        "independent_verification": False, "cross_family": False,
        "worktree_branch": "", "files_touched": [],
        "thinking_level": "high", "thinking_effective": "on",
    }
    single = execution._format_single_outcome(dict(base_res))
    assert single.startswith("HELPER RESULT")
    assert "thinking_level=high" in single
    assert "thinking_effective=on" in single

    # Equal requested/effective collapses to the single requested token.
    same = execution._format_single_outcome(
        dict(base_res, thinking_effective="high"))
    assert "thinking_level=high" in same
    assert "thinking_effective" not in same

    general = execution._format_single_outcome(dict(base_res, role="general"))
    assert general.startswith("SUBAGENT RESULT")
    assert "thinking_level=high" in general
    assert "thinking_effective=on" in general

    outcomes = [subagent.SubagentOutcome(
        "explore", "ses_fmt", True, "digest body", [],
        thinking_level="high", thinking_effective="on")]
    meta = {"ses_fmt": {"profile": "p", "model": "m"}}
    batch = execution._format_batch_outcomes(outcomes, meta)
    assert "thinking_level=high" in batch
    assert "thinking_effective=on" in batch

    # The fragment helper itself: default reports honestly, blank stays quiet.
    assert execution._thinking_result_fragment("default", "default") == \
        "thinking_level=default"
    assert execution._thinking_result_fragment("high", "high") == \
        "thinking_level=high"
    assert execution._thinking_result_fragment("", "") == ""


def test_legacy_tool_task_footer_includes_thinking_level(tmp_path,
                                                          monkeypatch):
    """The legacy `subagent.tool_task` HELPER RESULT footer carries the
    thinking level (and the effective level when it differs); the explicit
    request never mutates the parent config."""
    from a1_support import Scripted, make_project
    from pedacito import subagent, thinking
    from pedacito.llm import thinking_wire

    monkeypatch.setattr(
        thinking_wire, "_resolve_spec",
        lambda cfg: thinking.ThinkingSpec(
            mode="levels", levels=("low", "medium", "high", "xhigh"),
            default="high"))
    _root, idx, cfg = make_project(tmp_path, allow_subagents=True)

    client = Scripted([{"action": "done"}], "the digest text")
    out = subagent.tool_task(idx, cfg, client, "q?", thinking_level="high")
    assert out.startswith("HELPER RESULT")
    assert "thinking_level=high" in out
    assert "thinking_effective=high" in out
    assert getattr(cfg, "thinking_level", "default") == "default"

    # No request: the footer reports the default level honestly.
    out2 = subagent.tool_task(idx, cfg,
                              Scripted([{"action": "done"}], "d2"), "q2")
    assert out2.startswith("HELPER RESULT")
    assert "thinking_level=default" in out2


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
    # WP-91103A P0 repair: the default/last-tab refusal guard is GONE. Every
    # tab posts the real close (replace: true) and the server decides whether
    # to answer a fresh replacement tab -- no client-side refusal remains.
    assert "close_last_hint" not in js
    assert "guiTabCount() <= 1" not in js
    close_fn = js[js.index("function closeGuiSession"):]
    close_fn = close_fn[:close_fn.index("\nconst ATTN_LABELS")]
    assert "replace: true" in close_fn
    # Server-truth adoption: the fresh replacement / active session answer
    # drives the post-close tab switch (no stale default-tab assumption).
    assert "fresh_session_id ||" in close_fn
    assert "active_session_id" in close_fn
    # SessionTabItem routes EVERY tab's close through the same onClose path:
    # the isDefault refusal branch is gone.
    assert "const isDefault" not in js
    assert "onClose(sid)" in js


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
    # Invariant #7: a single-agent chat NEVER renders an empty subagent
    # panel -- the `gui.subagent.none_yet` placeholder and its showEmpty
    # branch are gone from chat.js entirely.
    assert "gui.subagent.none_yet" not in chat_js
    assert "subagent-none" not in chat_js
    assert "showEmpty" not in chat_js
    # A subagent child is never pushed into the top-level GUI tab list.
    assert "guiSessions" not in agents_js
    assert "guiSessions" not in chat_js


def test_subagent_card_thinking_and_collapsed_live_contract():
    agents_js = (STATIC / "views" / "agents.js").read_text(encoding="utf-8")
    # The header carries the model + thinking suffix with machine-readable
    # data attributes (requested level; effective when it differs).
    for token in ("subagent-card-model", "data-thinking-level",
                  "data-thinking-effective"):
        assert token in agents_js, token
    # Collapsed running cards keep the live activity + turn count in the
    # header (not only in the expanded body).
    for token in ("subagent-card-live-activity", "subagent-card-live-turns",
                  "liveCollapsed"):
        assert token in agents_js, token
    # The card branches from `sub.worktree_branch || sub.branch` (SSE rows may
    # carry either spelling) and token totals stay numeric.
    assert "sub.worktree_branch || sub.branch" in agents_js
    assert "sub.tokens_in || 0" in agents_js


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


def _dismiss_soft_overlay(page):
    """Dismiss the first-run welcome/editing auto-setup modal, if any.

    P0 (WP-91103A audit): the initial ``.overlay.soft`` (autoSetup) modal must
    never linger on the page -- it can intercept the clicks the tab/card
    assertions rely on (``#liveInlineCard .subagent-card-toggle``, the tab
    close buttons). Close it through its own modal close/cancel control (or
    the Escape handler), wait for it to detach, and fall back to closing the
    modal-stack entry outright so the shell is never left inert. Zero
    ``.overlay.soft`` elements remain when this helper returns.
    """
    try:
        page.wait_for_selector(".overlay.soft", timeout=1500)
    except Exception:
        return  # no auto-setup overlay on this load: nothing to dismiss
    close_btn = page.locator(".overlay.soft .modal-head button")
    if close_btn.count() > 0:
        try:
            close_btn.first.click(timeout=3000)
        except Exception:
            page.keyboard.press("Escape")
    else:
        page.keyboard.press("Escape")
    try:
        page.wait_for_selector(".overlay.soft", state="detached",
                               timeout=4000)
    except Exception:
        # Safe fallback: close the soft modal-stack entry (running its own
        # chrome restore) or detach it outright, then make sure the shell is
        # no longer inert.
        page.evaluate("""() => {
            const stack = (window.PDC && window.PDC.modalStack) || [];
            for (const m of stack.slice()) {
                const el = m && m.overlay;
                if (el && el.isConnected
                        && el.classList.contains('soft')) {
                    try { m.close(); } catch (e) { el.remove(); }
                }
            }
            const shell = document.getElementById('shell');
            if (shell) shell.style.removeProperty('pointer-events');
        }""")
        page.wait_for_selector(".overlay.soft", state="detached",
                               timeout=4000)
    assert page.locator(".overlay.soft").count() == 0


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
    # The first-run auto-setup overlay must never intercept the card/tab
    # clicks the assertions below rely on.
    _dismiss_soft_overlay(page)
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
                _dismiss_soft_overlay(page)
                page.wait_for_selector("#sessionTabs .sess-tab",
                                        timeout=8000)
                assert _dom_tab_order(page) == [sid_b, default_id, sid_c]

                # Park the shell on the secondary tab first: `sessions/new`
                # activates each fresh tab server-side, so sid_c is the
                # server's active session before any close happens.
                page.locator(
                    f"#sessionTabs .sess-tab"
                    f"[data-session-id='{sid_c}']").click()
                page.wait_for_function(
                    "() => document.querySelector("
                    f"'#sessionTabs .sess-tab.on"
                    f"[data-session-id=\"{sid_c}\"]') !== null",
                    timeout=8000)
                assert core.REGISTRY.active_id() == sid_c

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

                # The actually-active tab after the close is sid_c (it was
                # active before, closing a secondary tab never moved it) and
                # it is fresh: its transcript is empty on the server too.
                assert page.locator(
                    f"#sessionTabs .sess-tab.on"
                    f"[data-session-id='{sid_c}']").count() == 1
                assert core.REGISTRY.active_id() == sid_c
                status, state = gui.get(f"/api/state?session_id={sid_c}")
                assert status == 200
                assert state["messages"] == []

                # WP-91103A P0 repair: closing the default/first tab SUCCEEDS
                # -- it disappears from the tab bar, the remaining tab (sid_c)
                # keeps a consistent active state and no stale draft survives.
                page.locator(
                    f"#sessionTabs .sess-tab"
                    f"[data-session-id='{default_id}'] "
                    f".sess-tab-close").click()
                page.wait_for_function(
                    "() => !document.querySelector("
                    f"'#sessionTabs .sess-tab"
                    f"[data-session-id=\"{default_id}\"]')",
                    timeout=8000)
                assert _dom_tab_order(page) == [sid_c]
                assert page.locator(
                    f"#sessionTabs .sess-tab.on"
                    f"[data-session-id='{sid_c}']").count() == 1
                assert core.REGISTRY.active_id() == sid_c
                assert page.evaluate(
                    "() => window.PDC.S.activeSessionId") == sid_c
                drafts = page.evaluate(
                    "() => Object.keys(window.PDC.S.sessionDrafts || {})")
                assert default_id not in drafts

                # Closing the LAST remaining tab succeeds too: the server
                # reseeds a fresh EMPTY default tab and the shell activates
                # it -- never orphaned, never a stale draft/active state.
                page.locator(
                    f"#sessionTabs .sess-tab"
                    f"[data-session-id='{sid_c}'] "
                    f".sess-tab-close").click()
                page.wait_for_function(
                    "() => document.querySelector("
                    f"'#sessionTabs .sess-tab.on"
                    f"[data-session-id=\"{default_id}\"]') !== null",
                    timeout=8000)
                assert _dom_tab_order(page) == [default_id]
                assert page.locator("#sessionTabs .sess-tab.on").count() == 1
                assert page.evaluate(
                    "() => window.PDC.S.activeSessionId") == default_id
                assert core.REGISTRY.active_id() == default_id
                status, fresh_state = gui.get(
                    f"/api/state?session_id={default_id}")
                assert status == 200
                assert fresh_state["messages"] == []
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


@requires_pw
def test_playwright_subagent_card_thinking_suffix_and_collapsed_live(
    gui, hermetic_tab_order  # noqa: F811
):
    """The nested SubagentCard renders the model + thinking-level suffix
    (``model · level`` / ``model · level (effective)``), omits the suffix for
    an unset/default level, and a collapsed running card keeps the live
    activity + turn count in the HEADER (not only the expanded body) beside
    the status pill, elapsed clock and Cancel action."""
    from playwright.sync_api import sync_playwright

    job = core.STATE.begin_job("ask", "thinking cards")
    assert job is not None
    try:
        # a) requested == effective -> single "model · level" suffix.
        core.STATE.note_event("subagent_start", {
            "event": "subagent_start", "child_id": "card_think_a",
            "role": "general", "brief": "Inspect the tabs",
            "model": "qwen4-35b-a3b", "status": "running",
            "thinking_level": "high", "thinking_effective": "high"})
        core.STATE.note_event("subagent_step", {
            "event": "subagent_step", "child_id": "card_think_a",
            "step_index": 1, "action": "read", "summary": "scan repo",
            "tokens_in": 100, "tokens_out": 10})
        # b) requested != effective -> "model · level (effective)" suffix.
        core.STATE.note_event("subagent_start", {
            "event": "subagent_start", "child_id": "card_think_b",
            "role": "general", "brief": "Summarise the diff",
            "model": "deepseek-flash", "status": "running",
            "thinking_level": "high", "thinking_effective": "on"})
        core.STATE.note_event("subagent_step", {
            "event": "subagent_step", "child_id": "card_think_b",
            "step_index": 1, "action": "read", "summary": "scan diff",
            "tokens_in": 50, "tokens_out": 5})
        # c) unset/default thinking -> NO suffix at all.
        core.STATE.note_event("subagent_start", {
            "event": "subagent_start", "child_id": "card_think_c",
            "role": "general", "brief": "Plain helper run",
            "model": "qwen3-8b", "status": "running"})

        errors: list[str] = []
        url = f"http://127.0.0.1:{gui.port}/"
        with sync_playwright() as p:
            browser = _launch_chromium(p)
            try:
                page = _open_page(browser, url, errors)
                page.wait_for_selector(
                    "#liveInlineCard .subagent-card", timeout=8000)
                assert page.locator(
                    "#liveInlineCard .subagent-card").count() == 3

                # a) requested == effective: "qwen4-35b-a3b · high".
                card_a = page.locator(
                    "#liveInlineCard .subagent-card"
                    "[data-child-id='card_think_a']")
                model_a = card_a.locator(".subagent-card-model")
                assert model_a.count() == 1
                txt_a = model_a.inner_text()
                assert "qwen4-35b-a3b" in txt_a and "high" in txt_a
                assert "(" not in txt_a          # no parenthetical effective
                assert model_a.get_attribute(
                    "data-thinking-level") == "high"
                assert model_a.get_attribute(
                    "data-thinking-effective") == "high"

                # b) requested != effective: "deepseek-flash · high (on)".
                card_b = page.locator(
                    "#liveInlineCard .subagent-card"
                    "[data-child-id='card_think_b']")
                model_b = card_b.locator(".subagent-card-model")
                assert model_b.count() == 1
                txt_b = model_b.inner_text()
                assert "deepseek-flash" in txt_b
                assert "high" in txt_b and "(on)" in txt_b
                assert model_b.get_attribute(
                    "data-thinking-level") == "high"
                assert model_b.get_attribute(
                    "data-thinking-effective") == "on"

                # c) unset thinking: model only, NO suffix, no data attrs.
                card_c = page.locator(
                    "#liveInlineCard .subagent-card"
                    "[data-child-id='card_think_c']")
                model_c = card_c.locator(".subagent-card-model")
                assert model_c.count() == 1
                txt_c = model_c.inner_text()
                assert "qwen3-8b" in txt_c
                assert "\u00b7" not in txt_c     # middle-dot suffix omitted
                assert model_c.get_attribute("data-thinking-level") is None
                assert model_c.get_attribute(
                    "data-thinking-effective") is None

                # The collapsed running card keeps the live activity + turn
                # count in the HEADER while the body stays folded away.
                assert card_a.locator(".subagent-card-body").count() == 0
                head_a = card_a.locator(".subagent-card-head")
                live_act = head_a.locator(".subagent-card-live-activity")
                assert live_act.count() == 1
                assert "scan repo" in live_act.inner_text()
                live_turns = head_a.locator(".subagent-card-live-turns")
                assert live_turns.count() == 1
                assert "1" in live_turns.inner_text()
                # Status pill, elapsed clock and Cancel action ride along.
                assert head_a.locator(".subagent-pill").count() == 1
                assert card_a.locator(".subagent-card-elapsed").count() == 1
                assert card_a.locator(".subagent-cancel-btn").count() == 1

                # Expanding reveals the Model field with the same suffix.
                card_a.locator(".subagent-card-toggle").click()
                body_a = card_a.locator(".subagent-card-body")
                page.wait_for_selector(
                    "#liveInlineCard .subagent-card"
                    "[data-child-id='card_think_a'] .subagent-card-body",
                    timeout=8000)
                body_txt = body_a.inner_text()
                assert "qwen4-35b-a3b" in body_txt and "high" in body_txt

                page.close()
            finally:
                browser.close()
        assert errors == [], errors
    finally:
        core.STATE.end_job(job)
        _clear_child_records("card_think_a", "card_think_b", "card_think_c")
