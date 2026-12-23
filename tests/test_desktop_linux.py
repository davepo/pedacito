"""WP-8304 / WP-8503: Linux desktop shell, 2-tier launch model, and lazy-import guards.

All tests run offline with mocked ``sys.platform``, ``importlib.util.find_spec``,
and fake window objects so no real GUI toolkit or display server is needed. The
shell is the cross-platform PySide6 (QtWebEngine) window; these tests pin the
Linux-specific identity work (XDG ``.desktop`` entry), the context-menu
suppression, the clipboard bridge, and the server's clean fallback notices.
"""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito.gui import desktop as desktop_mod  # noqa: E402
from pedacito.gui import server as gui_server  # noqa: E402


# ------------------------------------------------------------ lazy-import guards

def test_constants_and_no_eager_gui_imports(monkeypatch):
    for mod in ("PySide6", "webview", "PyQt6", "PyQt5", "gi"):
        monkeypatch.delitem(sys.modules, mod, raising=False)
    importlib.reload(desktop_mod)
    assert desktop_mod._POPOUT_VIEWS == ("agent", "diff", "trace")
    assert desktop_mod._EDIT_ACTION_NAMES == ("Cut", "Copy", "Paste", "SelectAll")
    for mod in ("PySide6", "webview", "PyQt6", "PyQt5", "gi"):
        assert mod not in sys.modules


def test_find_spec_probe_does_not_import(monkeypatch):
    # Isolate from any GUI toolkit modules already imported by sibling tests
    # on the same worker; this test verifies the probe adds neither module.
    for mod in ("PySide6", "webview"):
        monkeypatch.delitem(sys.modules, mod, raising=False)
    seen: list[str] = []

    def fake_find_spec(name: str):
        seen.append(name)
        return SimpleNamespace(name=name) if name == "PySide6.QtWebEngineWidgets" else None

    monkeypatch.setattr(importlib.util, "find_spec", fake_find_spec)
    ok, reason = desktop_mod.desktop_available()
    assert ok is True and reason == ""
    assert seen == ["PySide6.QtWebEngineWidgets"]
    for mod in ("PySide6", "webview"):
        assert mod not in sys.modules


def test_desktop_probe_ignores_preimported_toolkit_modules(monkeypatch):
    monkeypatch.setitem(sys.modules, "PySide6", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "webview", SimpleNamespace())
    seen: list[str] = []

    def fake_find_spec(name: str):
        seen.append(name)
        return SimpleNamespace(name=name) if name == "PySide6.QtWebEngineWidgets" else None

    monkeypatch.setattr(importlib.util, "find_spec", fake_find_spec)
    ok, reason = desktop_mod.desktop_available()
    assert ok is True and reason == ""
    assert seen == ["PySide6.QtWebEngineWidgets"]


def test_desktop_available_missing_pyside6(monkeypatch):
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: None)
    ok, reason = desktop_mod.desktop_available()
    assert ok is False
    assert "PySide6" in reason and 'pedacito[desktop]' in reason


# ------------------------------------ QtWebEngine GPU/SIGTRAP environment guard

def test_linux_qtwebengine_env_disables_gpu_and_preserves_user_flags(monkeypatch):
    monkeypatch.delenv("PEDACITO_DESKTOP_GPU", raising=False)
    monkeypatch.setenv("QTWEBENGINE_CHROMIUM_FLAGS",
                       "--enable-features=VaapiVideoDecoder --user-flag")
    desktop_mod._configure_qtwebengine_env("linux")
    assert os.environ["QTWEBENGINE_CHROMIUM_FLAGS"] == (
        "--enable-features=VaapiVideoDecoder --user-flag "
        "--disable-gpu --disable-gpu-compositing")

    # Idempotent: a second call must not duplicate either flag.
    desktop_mod._configure_qtwebengine_env("linux")
    flags = os.environ["QTWEBENGINE_CHROMIUM_FLAGS"].split()
    assert flags.count("--disable-gpu") == 1
    assert flags.count("--disable-gpu-compositing") == 1


def test_linux_qtwebengine_env_opt_out_skips_gpu_flags(monkeypatch):
    monkeypatch.setenv("PEDACITO_DESKTOP_GPU", "1")
    monkeypatch.setenv("QTWEBENGINE_CHROMIUM_FLAGS", "--user-flag")
    desktop_mod._configure_qtwebengine_env("linux")
    assert os.environ["QTWEBENGINE_CHROMIUM_FLAGS"] == "--user-flag"


def test_linux_qtwebengine_env_respects_enable_gpu_flag(monkeypatch):
    monkeypatch.delenv("PEDACITO_DESKTOP_GPU", raising=False)
    monkeypatch.setenv("QTWEBENGINE_CHROMIUM_FLAGS", "--enable-gpu")
    desktop_mod._configure_qtwebengine_env("linux")
    assert os.environ["QTWEBENGINE_CHROMIUM_FLAGS"] == "--enable-gpu"


def test_non_linux_qtwebengine_env_untouched(monkeypatch):
    monkeypatch.delenv("PEDACITO_DESKTOP_GPU", raising=False)
    for plat in ("win32", "darwin"):
        monkeypatch.setenv("QTWEBENGINE_CHROMIUM_FLAGS", "--user-flag")
        desktop_mod._configure_qtwebengine_env(plat)
        assert os.environ["QTWEBENGINE_CHROMIUM_FLAGS"] == "--user-flag"
        monkeypatch.delenv("QTWEBENGINE_CHROMIUM_FLAGS")


# -------------------------------------------------- server.py clean stderr notice

def _fake_server_runner(monkeypatch):
    class FakeServer:
        server_address = ("127.0.0.1", 8765)

        def serve_forever(self):
            return None

        def shutdown(self):
            return None

        def server_close(self):
            return None

    monkeypatch.setattr(gui_server, "create_server", lambda port=0: FakeServer())
    monkeypatch.setattr(gui_server, "install_tee", lambda: None)
    monkeypatch.setattr(gui_server, "uninstall_tee", lambda orig: None)
    monkeypatch.setattr(gui_server, "install_runner", lambda: None)
    monkeypatch.setattr(gui_server, "uninstall_runner", lambda: None)
    monkeypatch.setattr(gui_server, "install_permission_broker", lambda: None)
    monkeypatch.setattr(gui_server, "uninstall_permission_broker", lambda: None)
    monkeypatch.setattr(gui_server.update_mod, "check_for_update_async", lambda **k: None)
    monkeypatch.setattr(gui_server.webbrowser, "open", lambda url: True)


def test_server_run_emits_clean_linux_fallback_notice_on_stderr(monkeypatch, capsys):
    monkeypatch.setattr(desktop_mod, "launch_desktop", lambda *a, **k: {
        "tier": 2, "native": False, "opened": False, "blocking": False,
        "reason": "PySide6 is not installed; install it with "
                  "`pip install \"pedacito[desktop]\"`",
    })
    _fake_server_runner(monkeypatch)

    gui_server.run(port=0, open_browser=False, browser_only=False)
    err = capsys.readouterr().err
    assert "Traceback" not in err
    assert 'pedacito[desktop]' in err
    assert "PySide6" in err


def test_server_run_reports_clean_launch_error_on_stderr(monkeypatch, capsys):
    monkeypatch.setattr(desktop_mod, "launch_desktop", lambda *a, **k: {
        "tier": 2, "native": False, "opened": False, "blocking": False,
        "reason": "RuntimeError: display unavailable",
    })
    _fake_server_runner(monkeypatch)

    gui_server.run(port=0, open_browser=False, browser_only=False)
    err = capsys.readouterr().err
    assert "Traceback" not in err
    assert "display unavailable" in err


def test_server_run_tier2_opens_default_browser(monkeypatch):
    opened: list[str] = []
    monkeypatch.setattr(desktop_mod, "launch_desktop", lambda *a, **k: {
        "tier": 2, "native": False, "opened": False, "blocking": False,
        "reason": "PySide6 is not installed",
    })
    _fake_server_runner(monkeypatch)
    monkeypatch.setattr(gui_server.webbrowser, "open",
                        lambda url: opened.append(url))

    gui_server.run(port=0, open_browser=True, browser_only=False)
    assert len(opened) == 1
    assert opened[0].startswith("http://127.0.0.1:")


def test_server_run_tier1_blocks_and_returns(monkeypatch):
    monkeypatch.setattr(desktop_mod, "launch_desktop", lambda *a, **k: {
        "tier": 1, "native": True, "opened": True, "blocking": True,
        "reason": "",
    })
    _fake_server_runner(monkeypatch)
    # Should return cleanly (no serve_forever loop) when the native window
    # already opened and closed.
    gui_server.run(port=0, open_browser=False, browser_only=False)


# -------------------------------------------- DesktopBridge clipboard fallback

def test_bridge_clipboard_read_write_success(monkeypatch):
    bridge = desktop_mod.DesktopBridge("http://127.0.0.1:8756/")
    store = {"text": ""}

    monkeypatch.setattr(desktop_mod, "_write_clipboard_text",
                        lambda t: store.__setitem__("text", t) or True)
    monkeypatch.setattr(desktop_mod, "_read_clipboard_text",
                        lambda: store["text"])

    wres = bridge.clipboard_write("pedacito clipboard")
    assert wres == {"ok": True}
    rres = bridge.clipboard_read()
    assert rres == {"ok": True, "text": "pedacito clipboard"}


def test_bridge_clipboard_never_raises_when_unavailable(monkeypatch):
    bridge = desktop_mod.DesktopBridge("http://127.0.0.1:8756/")

    def boom(*_a, **_k):
        raise RuntimeError("no clipboard")

    monkeypatch.setattr(desktop_mod, "_read_clipboard_text", boom)
    monkeypatch.setattr(desktop_mod, "_write_clipboard_text", boom)

    rres = bridge.clipboard_read()
    assert rres["ok"] is False
    assert rres["text"] == ""
    wres = bridge.clipboard_write("abc")
    assert wres["ok"] is False

    monkeypatch.setattr(desktop_mod, "_read_clipboard_text", lambda: None)
    monkeypatch.setattr(desktop_mod, "_write_clipboard_text", lambda _t: False)
    assert bridge.clipboard_read()["ok"] is False
    assert bridge.clipboard_write("abc")["ok"] is False


# --------------------------------------------------------- context menu (Qt)

class _FakeSignal:
    def __init__(self) -> None:
        self.slots: list = []

    def connect(self, slot) -> None:
        self.slots.append(slot)


class _FakePage:
    def __init__(self) -> None:
        self.requested: list[str] = []

    def action(self, act_id):
        self.requested.append(str(act_id))
        if act_id in ("Cut", "Copy", "Paste", "SelectAll", "InspectElement"):
            return SimpleNamespace(name=act_id)
        return None


class _FakeQtWebEngineView:
    def __init__(self) -> None:
        self._policy = 0  # Qt.NoContextMenu
        self.customContextMenuRequested = _FakeSignal()
        self._page = _FakePage()
        self.shown_menus: list[list[str]] = []

    def contextMenuPolicy(self) -> int:
        return self._policy

    def setContextMenuPolicy(self, policy: int) -> None:
        self._policy = policy

    def page(self):
        return self._page

    def show_context_menu(self, actions, pos=None) -> None:
        self.shown_menus.append([a.name for a in actions])


def test_enable_native_context_menu_qt_exposes_edit_actions_without_inspect():
    view = _FakeQtWebEngineView()
    assert desktop_mod._enable_native_context_menu(view) is True
    assert view.contextMenuPolicy() == 3  # Qt.CustomContextMenu
    assert len(view.customContextMenuRequested.slots) == 1

    actions = view.customContextMenuRequested.slots[0]((10, 20))
    names = [a.name for a in actions]
    assert names == ["Cut", "Copy", "Paste", "SelectAll"]
    assert "InspectElement" not in names
    assert view.shown_menus == [["Cut", "Copy", "Paste", "SelectAll"]]

    # Re-connecting is idempotent.
    assert desktop_mod._enable_native_context_menu(view) is True
    assert len(view.customContextMenuRequested.slots) == 1


def test_enable_native_context_menu_handles_none_and_unknown_windows():
    assert desktop_mod._enable_native_context_menu(None) is False
    assert desktop_mod._enable_native_context_menu(SimpleNamespace()) is False


# --------------------------------------------------- Linux taskbar/dock identity

def test_linux_desktop_entry_is_valid_and_idempotent(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg_data"))
    icon_path = desktop_mod._desktop_icon_path("linux")
    assert icon_path is not None

    first = desktop_mod._ensure_linux_desktop_entry(icon_path)
    assert first is not None and first.is_file()
    text = first.read_text(encoding="utf-8")
    assert "Exec=pedacito gui" in text
    assert f"StartupWMClass={desktop_mod._DESKTOP_APP_ID}" in text
    assert not desktop_mod._DESKTOP_APP_ID.endswith(".desktop")

    # Writing again is a no-op (same bytes, same path).
    assert desktop_mod._ensure_linux_desktop_entry(icon_path) == first


def test_linux_identity_returns_false_without_icon(monkeypatch):
    assert desktop_mod._prepare_desktop_app_identity(None, platform="linux") is False


def test_missing_display_falls_back_before_qt_can_abort(monkeypatch):
    import sys
    from types import SimpleNamespace
    from pedacito.gui import desktop

    class App:
        @staticmethod
        def instance():
            return None

        def __init__(self, argv):
            raise AssertionError("Qt must not start without a display")

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setitem(sys.modules, "PySide6.QtWidgets", SimpleNamespace(QApplication=App))
    for key in ("DISPLAY", "WAYLAND_DISPLAY", "QT_QPA_PLATFORM"):
        monkeypatch.delenv(key, raising=False)
    import pytest
    with pytest.raises(RuntimeError, match="No display"):
        desktop._ensure_qapplication()
    for plugins in ("wayland;xcb", "xcb;wayland", "wayland-egl; xcb:foo"):
        monkeypatch.setenv("QT_QPA_PLATFORM", plugins)
        with pytest.raises(RuntimeError, match="No display"):
            desktop._ensure_qapplication()
    monkeypatch.setattr(desktop, "desktop_available", lambda: (True, ""))
    monkeypatch.setattr(desktop, "_prepare_desktop_app_identity", lambda *a: None)
    monkeypatch.setattr(desktop, "_configure_qtwebengine_env", lambda: None)
    for module, name in (("QtCore", "QUrl"), ("QtGui", "QIcon"),
                         ("QtWebEngineWidgets", "QWebEngineView")):
        monkeypatch.setitem(sys.modules, "PySide6." + module, SimpleNamespace(**{name: object}))
    monkeypatch.setitem(sys.modules, "PySide6.QtWidgets",
                        SimpleNamespace(QApplication=App, QMainWindow=object))
    result = desktop.launch_desktop(object(), "http://127.0.0.1:3210/")
    assert result["tier"] == 2 and not result["blocking"]
    assert "No display" in result["reason"]
    monkeypatch.setenv("QT_QPA_PLATFORM", "xcb;offscreen")
    with pytest.raises(AssertionError, match="Qt must not start"):
        desktop._ensure_qapplication()
