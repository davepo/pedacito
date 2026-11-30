"""WP-5204: the optional pywebview desktop shell and its lazy-import contract.

The desktop shell (`pedacito.gui.desktop`) wraps the loopback web GUI in a
native OS WebView window with native file/folder pickers, drag-and-drop paths
and pop-out windows. `pywebview` is strictly optional and must be imported
LAZILY: importing `pedacito`, `pedacito.cli` and `pedacito.gui.server` must
never pull `webview` into `sys.modules`. Everything here runs offline.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# Reuse the GUI server fixture (a live loopback server) for the capabilities
# endpoint test.
from test_gui import gui  # noqa: F401, E402


# --- lazy-import contract ------------------------------------------------------

def test_core_imports_never_import_webview():
    # Fresh interpreter state for the modules under test (import is idempotent,
    # so this asserts the modules never *added* webview during import).
    import importlib

    import pedacito  # noqa: F401
    import pedacito.cli  # noqa: F401
    import pedacito.gui.server  # noqa: F401
    import pedacito.deps  # noqa: F401

    assert "webview" not in sys.modules
    # The desktop module itself must not import webview at module load.
    import pedacito.gui.desktop as desktop_mod  # noqa: F401
    assert "webview" not in sys.modules
    # Re-imports are cheap and must still not pull it in.
    importlib.reload(desktop_mod)
    assert "webview" not in sys.modules


# --- desktop_available ---------------------------------------------------------

def test_desktop_available_returns_tuple(monkeypatch):
    from pedacito.gui import desktop as desktop_mod

    monkeypatch.setattr(desktop_mod, "_find_spec", lambda m: False)
    ok, reason = desktop_mod.desktop_available()
    assert ok is False
    assert isinstance(reason, str) and reason
    assert "pywebview" in reason


def test_desktop_available_when_spec_present(monkeypatch):
    import types

    from pedacito.gui import desktop as desktop_mod

    fake_webview = types.ModuleType("webview")
    fake_webview.windows = []
    monkeypatch.setattr(desktop_mod, "_find_spec", lambda m: True)
    monkeypatch.setitem(sys.modules, "webview", fake_webview)
    try:
        ok, reason = desktop_mod.desktop_available()
    finally:
        sys.modules.pop("webview", None)
    assert ok is True
    assert reason == ""


# --- DesktopBridge -------------------------------------------------------------

def test_bridge_capabilities():
    from pedacito.gui.desktop import DesktopBridge

    caps = DesktopBridge().get_capabilities()
    assert caps == {"desktop": True, "native_pickers": True,
                    "drag_drop_paths": True, "popouts": True}


def test_bridge_pick_folder_without_webview(monkeypatch):
    from pedacito.gui.desktop import DesktopBridge

    monkeypatch.setattr("pedacito.gui.desktop._find_spec", lambda m: False)
    assert DesktopBridge().pick_folder("/tmp") is None


def test_bridge_pick_files_without_webview(monkeypatch):
    from pedacito.gui.desktop import DesktopBridge

    monkeypatch.setattr("pedacito.gui.desktop._find_spec", lambda m: False)
    assert DesktopBridge().pick_files("/tmp") == []


def test_bridge_popout_window_builds_url(monkeypatch):
    import webbrowser as _wb

    from pedacito.gui.desktop import DesktopBridge

    monkeypatch.setattr("pedacito.gui.desktop._find_spec", lambda m: False)
    opened = []
    monkeypatch.setattr(_wb, "open", lambda url: opened.append(url))
    bridge = DesktopBridge(base_url="http://127.0.0.1:8756/")
    out = bridge.popout_window("diff", title="Changes")
    assert out["ok"] is True
    assert out["view"] == "diff"
    assert "view=diff" in out["url"] and "popout=1" in out["url"]
    assert out["url"].startswith("http://127.0.0.1:8756/")
    assert opened == [out["url"]]


def test_bridge_popout_window_refuses_unknown_view(monkeypatch):
    import webbrowser as _wb

    from pedacito.gui.desktop import DesktopBridge

    opened = []
    monkeypatch.setattr(_wb, "open", lambda url: opened.append(url))
    out = DesktopBridge().popout_window("shell")
    assert out["ok"] is False
    assert "unknown pop-out view" in out["detail"]
    assert opened == []


# --- drag-and-drop path validation ---------------------------------------------

def test_validate_drop_paths(tmp_path, monkeypatch):
    from pedacito.gui.desktop import validate_drop_paths

    a = tmp_path / "a.txt"
    a.write_text("x", encoding="utf-8")
    # Paths are canonicalised (.. collapsed, symlinks resolved) and deduped.
    resolved = validate_drop_paths([str(a), str(tmp_path / "sub" / ".." / "a.txt"),
                                    str(a)])
    assert resolved == [str(a.resolve())]


def test_validate_drop_paths_drops_empty_entries(tmp_path):
    from pedacito.gui.desktop import validate_drop_paths

    assert validate_drop_paths(["", "   ", '""']) == []
    assert validate_drop_paths([]) == []
    assert validate_drop_paths(None) == []


def test_validate_drop_paths_accepts_dict_and_dedupes(tmp_path):
    from pedacito.gui.desktop import validate_drop_paths

    a = tmp_path / "a.txt"
    a.write_text("x", encoding="utf-8")
    out = validate_drop_paths({"files": [str(a), str(a)]})
    assert out == [str(a.resolve())]


# --- capabilities endpoint -----------------------------------------------------

def test_desktop_capabilities_endpoint_reports_browser_fallback(gui):  # noqa: F811
    status, j = gui.get("/api/desktop/capabilities")
    assert status == 200
    assert j == {"desktop": False, "native_pickers": False,
                 "drag_drop_paths": False, "popouts": False}


def test_close_windows_destroys_all_open_windows(monkeypatch):
    from types import SimpleNamespace
    from pedacito.gui import desktop

    destroyed: list[str] = []
    fake_webview = SimpleNamespace(windows=[
        SimpleNamespace(destroy=lambda: destroyed.append("main")),
        SimpleNamespace(destroy=lambda: destroyed.append("popout")),
    ])
    monkeypatch.setitem(sys.modules, "webview", fake_webview)
    assert desktop.close_windows() == 2
    assert destroyed == ["main", "popout"]

    bridge = desktop.DesktopBridge("http://127.0.0.1:9999")
    res = bridge.close_app()
    assert res == {"ok": True, "closed": 2}


def test_shutdown_server_closes_desktop_windows_when_active(monkeypatch):
    from pedacito.gui import desktop, server

    calls: list[str] = []
    monkeypatch.setattr(server, "DESKTOP_ACTIVE", True)
    monkeypatch.setattr(server, "_SERVER", None)
    monkeypatch.setattr(server.time, "sleep", lambda _s: None)
    monkeypatch.setattr(desktop, "close_windows",
                        lambda: (calls.append("close"), 1)[1])
    server.shutdown_server()
    assert calls == ["close"]


def test_settings_modal_is_wide_resizable_and_profile_names_wrap():
    from pathlib import Path
    static = Path(__file__).resolve().parents[1] / "pedacito" / "gui" / "static"
    css = (static / "app.css").read_text(encoding="utf-8")
    js = (static / "settings.js").read_text(encoding="utf-8")
    assert ".modal.settings-modal" in css
    assert "resize: both" in css
    assert "white-space: normal" in css
    assert "settings-modal" in js
    assert "{ wide: true }" in js
    assert "class: 'pname grow'" in js
