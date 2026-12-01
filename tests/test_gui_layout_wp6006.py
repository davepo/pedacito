"""WP-6006C regression coverage for the GUI layout & invariant patchset.

Covers the four surfaces the remediation touched, without a browser:
  1. `/api/context/suggest?q=session:` returns matching SessionStore ids.
  2. The native pop-out route hooks (`?view=agent|diff&popout=1`).
  3. The 7-locale switcher (`PDC.setLang`, `#langSwitch`).
  4. The CSS flex-budget / dropdown / popover invariants that replaced the
     brittle `height: calc(100vh - 210px)` and the `#topbar` overflow clip.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from pedacito.gui import core as gui_core

# `gui` below is test_gui's server fixture; pytest injects it per test.
# ruff: noqa: F811
from test_gui import gui  # noqa: F401

STATIC = Path(__file__).resolve().parent.parent / "pedacito" / "gui" / "static"


def _read(rel: str) -> str:
    return (STATIC / rel).read_text(encoding="utf-8")


# ------------------------------------------------------------ @session picker


def test_context_suggest_returns_sessions(gui, tmp_path):
    from pedacito import session_store

    root = tmp_path / "project"
    root.mkdir()
    gui_core.STATE.root = root
    try:
        with session_store.SessionStore(root) as store:
            store.create_session(title="Fix login timeout", mode="task")
            store.create_session(title="Inventory route tidy", mode="task")

        status, body = gui.get("/api/context/suggest?q=session:")
        assert status == 200 and body["ok"] is True
        sessions = body.get("sessions") or []
        assert sessions, "no session suggestions returned"
        for s in sessions:
            assert s["kind"] == "session"
            assert s["insert"].startswith("@session:")
            assert s["session_id"] if "session_id" in s else s["label"]

        # A filtered query only returns matching ids (matched on title too).
        status, body = gui.get("/api/context/suggest?q=session:fix")
        assert status == 200
        matches = [x for x in body["items"] if x.get("kind") == "session"]
        assert matches
        assert any("fix" in (x.get("detail") or "").lower() for x in matches)
    finally:
        gui_core.STATE.root = None


def test_context_suggest_non_session_query_is_unchanged(gui, tmp_path):
    # Ordinary `@` queries still resolve files/symbols (no session branch).
    gui_core.STATE.root = tmp_path / "p"
    (tmp_path / "p").mkdir()
    (tmp_path / "p" / "app.py").write_text("def hello():\n    pass\n",
                                            encoding="utf-8")
    try:
        status, body = gui.get("/api/context/suggest?q=app")
        assert status == 200 and body["ok"] is True
        assert "sessions" in body
        assert all(x["kind"] in ("file", "symbol")
                   for x in body["items"])
    finally:
        gui_core.STATE.root = None


# ------------------------------------------------------------- pop-out routes


def test_popout_route_js_hooks():
    app = _read("app.js")
    assert "function initPopout" in app
    assert "params.get('popout')" in app
    assert "params.get('view')" in app
    assert "document.body.dataset.popout = '1'" in app
    assert 'id="popout"' in app
    assert "data-popout=${popout}" in app
    assert "S.ui.popout" in app
    # The workspace chrome stays mounted so the audit's `#topbar` wait passes;
    # it is hidden by CSS (body[data-popout="1"]) instead of being removed.
    assert '<${TopBar} />' in app


def test_popout_route_css_hooks():
    css = _read("app.css")
    assert 'body[data-popout="1"]' in css
    assert "#popout { display: none; }" in css
    assert 'body[data-popout="1"] #popout { display: flex' in css
    # Workspace chrome below the topbar is hidden in pop-out; #topbar stays
    # mounted and visible (the audit's pop-out case waits on it as a load signal).
    for sel in ("#sessionArea", "#app", "#telemetryBar", "#mobileTabs"):
        assert f'body[data-popout="1"] {sel}' in css


# ------------------------------------------------------------ 7-locale switch


def test_lang_switcher_supports_all_seven_locales():
    app = _read("app.js")
    assert "const SUPPORTED_LANGS = ['en', 'es', 'fr', 'de', 'pt-br', 'ja', 'zh']" in app
    assert "function normalizeLang" in app
    assert "LANG_LABELS" in app
    assert 'id="langSwitch"' in app
    assert "<select" in app
    # setLang no longer collapses every language to ES/EN.
    assert "=== 'es' ? 'es' : 'en'" not in app


# ------------------------------------------------------------ CSS invariants


def test_composer_and_messages_flex_budget():
    css = _read("app.css")
    assert "#messages { flex: 1 1 0; overflow-y: auto; padding: 12px;\n  display: flex; flex-direction: column; gap: 10px; min-height: 0;" in css
    assert "max-height: 55vh; overflow-y: auto" in css
    assert "#composerBtns { display: flex; flex-wrap: wrap" in css
    assert "position: sticky; bottom: 0" in css
    assert "#app {\n  flex: 1 1 0; min-height: 0;" in css


def test_no_brittle_height_calc_and_no_topbar_clip():
    css = _read("app.css")
    assert "height: calc(100vh - 210px);" not in css
    assert "#topbar { max-width: 100%; min-width: 0; overflow-x: hidden; }" not in css


def test_session_bar_scroll_track_and_pinned_buttons():
    css = _read("app.css")
    assert ".session-tabs {" in css
    assert "overflow-x: auto" in css
    assert "#newGuiSession, #sessionsToggle { flex: none; white-space: nowrap; }" in css
    app = _read("app.js")
    assert 'id="sessionTabs"' in app
    assert "function scrollSessionTabs" in app


def test_dropdown_and_ctxmenu_are_viewport_fixed():
    css = _read("app.css")
    assert ".dropdown { position: fixed; z-index: 200;" in css
    assert "max-height: calc(100vh - var(--menu-top, 0px) - 12px); overflow-y: auto" in css
    assert "#ctxMenu { position: fixed; z-index: 220;" in css


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
