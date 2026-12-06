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

def test_constants_and_no_eager_gui_imports(monkeypatch):
    # A prior test in this worker may already have imported `webview` (the
    # desktop taskbar/context-menu tests exercise it against the installed
    # pywebview). Clear the optional GUI modules and re-execute the module so
    # the lazy-import contract is what we actually assert, not leftover state.
    for mod in ("webview", "PyQt6", "PySide6", "PyQt5", "gi"):
        monkeypatch.delitem(sys.modules, mod, raising=False)
    importlib.reload(desktop_mod)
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
    # Same worker-pollution guard as above: only the modules THIS call must not
    # import matter, so drop any pre-existing `webview` first.
    for mod in ("webview", "PyQt6", "PySide6", "PyQt5", "gi"):
        monkeypatch.delitem(sys.modules, mod, raising=False)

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


class _FakeLinuxEvent:
    def __init__(self) -> None:
        self.handlers: list = []

    def __iadd__(self, fn):
        self.handlers.append(fn)
        return self

    def emit(self, *args, **kwargs) -> None:
        for fn in list(self.handlers):
            fn(*args, **kwargs)


def test_enable_linux_context_menu_gtk_real_pywebview_layout_and_before_show(monkeypatch):
    """Reproduces real pywebview/platforms/gtk.py: window.native is a
    Gtk.ApplicationWindow (no .webview attr), the WebKit2.WebView lives on
    BrowserView.instances[uid].webview, and neither exists until before_show."""
    before_show = _FakeLinuxEvent()
    shown = _FakeLinuxEvent()
    loaded = _FakeLinuxEvent()
    window = SimpleNamespace(
        uid="master",
        native=None,
        events=SimpleNamespace(before_show=before_show, shown=shown, loaded=loaded),
    )

    fake_gtk_mod = types.ModuleType("webview.platforms.gtk")
    fake_gtk_mod.BrowserView = SimpleNamespace(instances={})
    monkeypatch.setitem(sys.modules, "webview.platforms.gtk", fake_gtk_mod)

    # Pre-start: BrowserView does not exist yet; lifecycle events get wired.
    assert desktop_mod._enable_linux_context_menu(window) is True
    assert len(before_show.handlers) == 1

    # BrowserView.__init__ creates Gtk.ApplicationWindow (no .webview!) and
    # registers BrowserView.instances["master"] with .webview = WebKit2.WebView,
    # connects pywebview's blanket blocker, then fires before_show.
    webkit_view = _FakeGtkWebKitView()
    gtk_app_window = SimpleNamespace()  # intentionally has NO .webview attribute
    window.native = gtk_app_window
    fake_gtk_mod.BrowserView.instances["master"] = SimpleNamespace(
        window=gtk_app_window, webview=webkit_view
    )
    before_show.emit()

    assert webkit_view.disconnected == [1]
    assert len(webkit_view.handlers["context-menu"]) == 1

    # Subsequent shown/loaded events are idempotent and don't double-connect.
    shown.emit()
    loaded.emit()
    assert len(webkit_view.handlers["context-menu"]) == 1


def test_enable_linux_context_menu_gtk_walks_container_children_when_instances_missing(monkeypatch):
    """Even without BrowserView.instances, walking Gtk.ApplicationWindow ->
    Gtk.ScrolledWindow -> WebKit2.WebView locates the WebView widget."""

    class FakeWebKit2WebView(_FakeGtkWebKitView):
        pass

    webkit_view = FakeWebKit2WebView()
    scrolled = SimpleNamespace(get_children=lambda: [webkit_view])
    app_window = SimpleNamespace(get_children=lambda: [scrolled])
    window = SimpleNamespace(uid="unknown", native=app_window)

    monkeypatch.setattr(desktop_mod.sys, "platform", "win32")
    assert desktop_mod._enable_linux_context_menu(window) is True
    assert webkit_view.disconnected == [1]
    assert len(webkit_view.handlers["context-menu"]) == 1


def test_enable_linux_context_menu_qt_targets_webview_not_qmainwindow(monkeypatch):
    """Reproduces real pywebview/platforms/qt.py: window.native is BrowserView
    (a QMainWindow which ALSO has setContextMenuPolicy), while the actual
    QWebEngineView with NoContextMenu lives at native.webview."""

    class FakeMainWindow:
        def __init__(self, wv) -> None:
            self.webview = wv
            self.policy = 1  # DefaultContextMenu on QMainWindow

        def setContextMenuPolicy(self, policy: int) -> None:
            self.policy = policy

    qt_webview = _FakeQtWebEngineView()
    main_win = FakeMainWindow(qt_webview)
    before_show = _FakeLinuxEvent()
    window = SimpleNamespace(
        uid="master",
        native=None,
        events=SimpleNamespace(before_show=before_show),
    )

    assert desktop_mod._enable_linux_context_menu(window) is True
    window.native = main_win
    before_show.emit()

    # Must update the QWebEngineView, NOT the outer QMainWindow!
    assert qt_webview.contextMenuPolicy() == 3
    assert len(qt_webview.customContextMenuRequested.slots) == 1
    assert main_win.policy == 1

    # Re-emitting before_show does not duplicate signal connections.
    before_show.emit()
    assert len(qt_webview.customContextMenuRequested.slots) == 1


def test_launch_startup_callback_runs_linux_context_menu_only_on_linux_non_debug(monkeypatch):
    calls: list[tuple[str, object]] = []
    fake_window = SimpleNamespace(id="win")
    pop_window = SimpleNamespace(id="pop")
    created: list[SimpleNamespace] = []

    def fake_create_window(*_a, **_k):
        win = fake_window if not created else pop_window
        created.append(win)
        return win

    fake_webview = types.ModuleType("webview")
    fake_webview.windows = [fake_window]
    fake_webview.create_window = fake_create_window

    def fake_start(cb, win, debug=False):
        cb(win)

    fake_webview.start = fake_start
    monkeypatch.setitem(sys.modules, "webview", fake_webview)
    monkeypatch.setattr(desktop_mod, "desktop_available", lambda: (True, ""))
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
    # Pre-start hook + _on_started hook both wire Linux context menu.
    assert calls == [("ctx", fake_window), ("dnd", fake_window), ("ctx", fake_window)]

    # Linux non-debug pop-out window also wires Linux context menu.
    calls.clear()
    res = desktop_mod.DesktopBridge("http://127.0.0.1:9999", debug=False).popout_window("diff")
    assert res["ok"] is True and res["native"] is True
    assert calls == [("ctx", pop_window)]

    calls.clear()
    created.clear()
    assert desktop_mod.launch(DummyServer(), "http://127.0.0.1:9999", debug=True) == "started"
    assert calls == [("dnd", fake_window)]

    calls.clear()
    created.clear()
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
