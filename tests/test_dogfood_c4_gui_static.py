"""Deterministic static regression tests for R-404 GUI tab switching & thinking dropdown."""
from __future__ import annotations

from pathlib import Path

APP_JS = Path(__file__).resolve().parent.parent / "pedacito" / "gui" / "static" / "app.js"


def _read_app_js() -> str:
    return APP_JS.read_text(encoding="utf-8")


def test_new_gui_session_switches_active_tab_and_sse() -> None:
    src = _read_app_js()
    # newGuiSession must call /api/gui/sessions/new and switchGuiSession to the new id
    new_idx = src.index("function newGuiSession()")
    new_block = src[new_idx : new_idx + 450]
    assert "/api/gui/sessions/new" in new_block
    assert "switchGuiSession(" in new_block

    # switchGuiSession must update S.activeSessionId and loadSnapshot (which
    # cleanly reconnects SSE and refreshes state without replaying old toasts).
    sw_idx = src.index("function switchGuiSession(sid, opts)")
    sw_end = src.index("function newGuiSession()", sw_idx)
    sw_block = src[sw_idx:sw_end]
    assert "S.activeSessionId = next;" in sw_block
    assert "loadSnapshot();" in sw_block

    # PDC.api and eventsUrl must bind to S.activeSessionId when not gui-default
    assert "headers['X-Pedacito-Session'] = S.activeSessionId;" in src
    assert "'session_id=' + encodeURIComponent(S.activeSessionId)" in src


def test_thinking_dropdown_sends_session_id_without_persisting_and_syncs_on_tab_switch() -> None:
    src = _read_app_js()
    th_idx = src.index("function setThinkingLevel(level)")
    th_block = src[th_idx : th_idx + 450]
    assert "const sid = S.activeSessionId || GUI_DEFAULT_SESSION;" in th_block
    assert "PDC.api('/api/thinking', { level: level, session_id: sid, persist: false })" in th_block

    sel_idx = src.index("function ThinkingSelect(props)")
    sel_block = src[sel_idx : sel_idx + 1800]
    assert 'id="topbarThinkingSelect"' in sel_block
    assert "el.dataset.session !== S.activeSessionId" in sel_block
    assert "el.dataset.session = S.activeSessionId;" in sel_block
