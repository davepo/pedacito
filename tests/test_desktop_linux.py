"""WP-7004: Linux desktop shell preflight, context menu, clipboard, and lazy-import guards.

All tests run offline with mocked ``sys.platform``, ``importlib.util.find_spec``,
and fake Qt/GTK window objects so no real GUI toolkit or display server is needed.
"""

from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito.gui import desktop as desktop_mod  # noqa: E402
from pedacito.gui import server as gui_server  # noqa: E402


# ------------------------------------------------------------ lazy-import guards

def test_constants_and_no_eager_gui_imports():
    assert desktop_mod.LINUX_QT_BACKENDS == (
        "PyQt6.QtWebEngineWidgets",
        "PySide6.QtWebEngineWidgets",
        "PyQt5.QtWebEngineWidgets",
    )
    assert desktop_mod.LINUX_GTK_BACKENDS == ("gi",)
    for mod in ("webview", "PyQt6", "PySide6", "PyQt5", "gi"):
        assert mod not in sys.modules


def test_probe_linux_backend_uses_find_spec_without_importing(monkeypatch):
    seen: list[str] = []

    def fake_find_spec(name: str):
        seen.append(name)
        if name == "PyQt6.QtWebEngineWidgets":
            return SimpleNamespace(name=name)
        return None

    monkeypatch.setattr(importlib.util, "find_spec", fake_find_spec)
    backend, detail = desktop_mod.probe_linux_backend()
    assert backend == "qt"
    assert detail == "PyQt6.QtWebEngineWidgets"
    assert seen == ["PyQt6.QtWebEngineWidgets"]
    for mod in ("webview", "PyQt6", "PySide6", "PyQt5", "gi"):
        assert mod not in sys.modules


# -------------------------------------------------------- probe_linux_backend()

def test_probe_linux_backend_detects_pyside6_and_pyqt5(monkeypatch):
    for expected_mod in ("PySide6.QtWebEngineWidgets", "PyQt5.QtWebEngineWidgets"):
        monkeypatch.setattr(
            importlib.util,
            "find_spec",
            lambda name, target=expected_mod: SimpleNamespace(name=name) if name == target else None,
        )
        backend, detail = desktop_mod.probe_linux_backend()
        assert backend == "qt"
        assert detail == expected_mod


def test_probe_linux_backend_detects_gtk_when_no_qt(monkeypatch):
    monkeypatch.setattr(
        importlib.util,
        "find_spec",
        lambda name: SimpleNamespace(name=name) if name == "gi" else None,
    )
    backend, detail = desktop_mod.probe_linux_backend()
    assert backend == "gtk"
    assert detail == "gi"


def test_probe_linux_backend_rejects_qtpy_only_and_handles_missing_parent(monkeypatch):
    def fake_find_spec(name: str):
        if name == "qtpy":
            return SimpleNamespace(name="qtpy")
        if name.startswith("PyQt6."):
            raise ModuleNotFoundError("No module named 'PyQt6'")
        return None

    monkeypatch.setattr(importlib.util, "find_spec", fake_find_spec)
    backend, reason = desktop_mod.probe_linux_backend()
    assert backend is None
    assert 'pywebview[qt]' in reason
    assert 'pywebview[gtk]' in reason
    assert "--system-site-packages" in reason


# ----------------------------------------------------------- desktop_available()

def test_desktop_available_linux_without_backend_never_imports_webview(monkeypatch):
    monkeypatch.setattr(desktop_mod.sys, "platform", "linux")
    monkeypatch.delitem(sys.modules, "webview", raising=False)
    monkeypatch.setattr(
        importlib.util,
        "find_spec",
        lambda name: SimpleNamespace(name=name) if name == "webview" else None,
    )

    ok, reason = desktop_mod.desktop_available()
    assert ok is False
    assert "webview" not in sys.modules
    assert 'pip install "pywebview[qt]"' in reason
    assert 'pip install "pywebview[gtk]"' in reason
    assert "--system-site-packages" in reason


def test_desktop_available_linux_with_qt_backend_succeeds(monkeypatch):
    fake_webview = types.ModuleType("webview")
    fake_webview.windows = []
    monkeypatch.setattr(desktop_mod.sys, "platform", "linux")
    monkeypatch.setitem(sys.modules, "webview", fake_webview)
    monkeypatch.setattr(
        importlib.util,
        "find_spec",
        lambda name: SimpleNamespace(name=name)
        if name in ("webview", "PyQt6.QtWebEngineWidgets")
        else None,
    )

    ok, reason = desktop_mod.desktop_available()
    assert ok is True
    assert reason == ""


def test_desktop_available_non_linux_skips_linux_backend_probe(monkeypatch):
    fake_webview = types.ModuleType("webview")
    fake_webview.windows = []
    called: list[bool] = []
    monkeypatch.setattr(
        desktop_mod, "probe_linux_backend",
        lambda: (called.append(True), ("qt", "x"))[1],
    )
    monkeypatch.setattr(
        importlib.util,
        "find_spec",
        lambda name: SimpleNamespace(name=name) if name == "webview" else None,
    )
    monkeypatch.setitem(sys.modules, "webview", fake_webview)

    for plat in ("win32", "darwin"):
        monkeypatch.setattr(desktop_mod.sys, "platform", plat)
        ok, reason = desktop_mod.desktop_available()
        assert ok is True
        assert reason == ""
    assert called == []


# -------------------------------------------------- server.py clean stderr notice

def test_server_run_emits_clean_linux_fallback_notice_on_stderr(monkeypatch, capsys):
    monkeypatch.setattr(desktop_mod.sys, "platform", "linux")
    monkeypatch.setattr(
        importlib.util,
        "find_spec",
        lambda name: SimpleNamespace(name=name) if name == "webview" else None,
    )
    monkeypatch.delitem(sys.modules, "webview", raising=False)

    launched: list[bool] = []
    monkeypatch.setattr(desktop_mod, "launch", lambda *a, **k: launched.append(True) or "started")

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

    gui_server.run(port=0, open_browser=False, browser_only=False)
    err = capsys.readouterr().err
    assert launched == []
    assert "Traceback" not in err
    assert "QtBindingsNotFoundError" not in err
    assert 'pip install "pywebview[qt]"' in err
    assert "--system-site-packages" in err


def test_server_run_reports_clean_launch_error_on_stderr(monkeypatch, capsys):
    monkeypatch.setattr(desktop_mod, "desktop_available", lambda: (True, ""))
    monkeypatch.setattr(desktop_mod, "_LAST_LAUNCH_ERROR", "RuntimeError: display unavailable")
    monkeypatch.setattr(desktop_mod, "launch", lambda *a, **k: "failed")

    class FakeServer:
        server_address = ("127.0.0.1", 8766)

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

    gui_server.run(port=0, open_browser=False, browser_only=False)
    err = capsys.readouterr().err
    assert "Traceback" not in err
    assert "display unavailable" in err


# ------------------------------------------ _enable_linux_context_menu (Qt/GTK)

class _FakeQtSignal:
    def __init__(self) -> None:
        self.slots: list = []

    def connect(self, slot) -> None:
        self.slots.append(slot)


class _FakeQtPage:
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
        self.customContextMenuRequested = _FakeQtSignal()
        self._page = _FakeQtPage()
        self.shown_menus: list[list[str]] = []

    def contextMenuPolicy(self) -> int:
        return self._policy

    def setContextMenuPolicy(self, policy: int) -> None:
        self._policy = policy

    def page(self):
        return self._page

    def show_context_menu(self, actions, pos=None) -> None:
        self.shown_menus.append([a.name for a in actions])


def test_enable_linux_context_menu_qt_exposes_edit_actions_without_inspect():
    view = _FakeQtWebEngineView()
    window = SimpleNamespace(native=SimpleNamespace(view=view))

    assert desktop_mod._enable_linux_context_menu(window) is True
    assert view.contextMenuPolicy() == 3  # Qt.CustomContextMenu replaces Qt.NoContextMenu
    assert len(view.customContextMenuRequested.slots) == 1

    actions = view.customContextMenuRequested.slots[0]((10, 20))
    names = [a.name for a in actions]
    assert names == ["Cut", "Copy", "Paste", "SelectAll"]
    assert "InspectElement" not in names
    assert view.shown_menus == [["Cut", "Copy", "Paste", "SelectAll"]]


class _FakeGtkContextMenuItem:
    def __init__(self, action: str) -> None:
        self.action = action

    def get_stock_action(self) -> str:
        return self.action


class _FakeGtkContextMenu:
    def __init__(self, items: list[_FakeGtkContextMenuItem]) -> None:
        self._items = list(items)

    def get_items(self):
        return list(self._items)

    def remove(self, item) -> None:
        self._items.remove(item)


class _FakeGtkWebKitView:
    def __init__(self) -> None:
        self.handlers: dict[str, list[tuple[int, object]]] = {
            "context-menu": [(1, lambda *a: True)],
        }
        self._next_id = 2
        self.disconnected: list[int] = []

    def disconnect(self, handler_id: int) -> None:
        self.disconnected.append(handler_id)

    def connect(self, signal_name: str, fn) -> int:
        hid = self._next_id
        self._next_id += 1
        self.handlers.setdefault(signal_name, []).append((hid, fn))
        return hid


def test_enable_linux_context_menu_gtk_filters_inspect_and_keeps_edit():
    webkit_view = _FakeGtkWebKitView()
    window = SimpleNamespace(native=SimpleNamespace(webview=webkit_view))

    assert desktop_mod._enable_linux_context_menu(window) is True
    # Blanket blocker (id=1) was disconnected and replaced with our filter.
    assert webkit_view.disconnected == [1]
    assert len(webkit_view.handlers["context-menu"]) == 1
    _hid, filter_cb = webkit_view.handlers["context-menu"][0]

    menu = _FakeGtkContextMenu([
        _FakeGtkContextMenuItem("CUT"),
        _FakeGtkContextMenuItem("COPY"),
        _FakeGtkContextMenuItem("PASTE"),
        _FakeGtkContextMenuItem("SELECT_ALL"),
        _FakeGtkContextMenuItem("INSPECT_ELEMENT"),
    ])
    suppress = filter_cb(webkit_view, menu, None, None)
    assert suppress is False  # show the filtered menu
    assert [i.get_stock_action() for i in menu.get_items()] == [
        "CUT",
        "COPY",
        "PASTE",
        "SELECT_ALL",
    ]

    inspect_only = _FakeGtkContextMenu([_FakeGtkContextMenuItem("INSPECT_ELEMENT")])
    assert filter_cb(webkit_view, inspect_only, None, None) is True
    assert inspect_only.get_items() == []


def test_enable_linux_context_menu_handles_none_and_unknown_windows():
    assert desktop_mod._enable_linux_context_menu(None) is False
    assert desktop_mod._enable_linux_context_menu(SimpleNamespace()) is False


def test_launch_startup_callback_runs_linux_context_menu_only_on_linux_non_debug(monkeypatch):
    calls: list[tuple[str, object]] = []
    fake_window = SimpleNamespace(id="win")

    fake_webview = types.ModuleType("webview")
    fake_webview.windows = [fake_window]
    fake_webview.create_window = lambda *a, **k: fake_window

    def fake_start(cb, win, debug=False):
        cb(win)

    fake_webview.start = fake_start
    monkeypatch.setitem(sys.modules, "webview", fake_webview)
    monkeypatch.setattr(desktop_mod, "drag_drop_handler", lambda w: calls.append(("dnd", w)))
    monkeypatch.setattr(desktop_mod, "_enable_linux_context_menu", lambda w: calls.append(("ctx", w)) or True)

    class DummyServer:
        def serve_forever(self):
            return None

        def shutdown(self):
            return None

        def server_close(self):
            return None

    monkeypatch.setattr(desktop_mod.sys, "platform", "linux")
    assert desktop_mod.launch(DummyServer(), "http://127.0.0.1:9999", debug=False) == "started"
    assert calls == [("dnd", fake_window), ("ctx", fake_window)]

    calls.clear()
    assert desktop_mod.launch(DummyServer(), "http://127.0.0.1:9999", debug=True) == "started"
    assert calls == [("dnd", fake_window)]

    calls.clear()
    monkeypatch.setattr(desktop_mod.sys, "platform", "win32")
    assert desktop_mod.launch(DummyServer(), "http://127.0.0.1:9999", debug=False) == "started"
    assert calls == [("dnd", fake_window)]


# -------------------------------------------- DesktopBridge clipboard fallback

def test_bridge_clipboard_read_write_success(monkeypatch):
    bridge = desktop_mod.DesktopBridge("http://127.0.0.1:8756/")
    store = {"text": ""}

    monkeypatch.setattr(desktop_mod, "_write_clipboard_text", lambda t: store.__setitem__("text", t) or True)
    monkeypatch.setattr(desktop_mod, "_read_clipboard_text", lambda: store["text"])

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
