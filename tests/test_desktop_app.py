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


# --- Windows WebView2 context-menu restoration (WP-8018) -----------------------

class _FakeWinEvent:
    def __init__(self) -> None:
        self.handlers: list = []

    def __iadd__(self, fn):
        self.handlers.append(fn)
        return self

    def emit(self, *args, **kwargs) -> None:
        for fn in list(self.handlers):
            fn(*args, **kwargs)


def test_windows_context_menu_enables_default_menu_and_keeps_devtools_off(monkeypatch):
    from types import SimpleNamespace
    import types
    from pedacito.gui import desktop

    settings = SimpleNamespace(
        AreDefaultContextMenusEnabled=False,
        AreDevToolsEnabled=True,
    )
    invoked: list[bool] = []

    class FakeWebView2:
        CoreWebView2 = SimpleNamespace(Settings=settings)
        InvokeRequired = True

        def Invoke(self, fn):
            invoked.append(True)
            fn()

    wv2 = FakeWebView2()
    fake_form = SimpleNamespace(browser=SimpleNamespace(webview=wv2))
    fake_winforms = types.ModuleType("webview.platforms.winforms")
    fake_winforms.BrowserView = SimpleNamespace(instances={"win-1": fake_form})
    monkeypatch.setitem(sys.modules, "webview.platforms.winforms", fake_winforms)

    win = SimpleNamespace(uid="win-1", events=SimpleNamespace(loaded=_FakeWinEvent()))
    assert desktop._enable_windows_context_menu(win) is True
    assert invoked == [True]
    assert settings.AreDefaultContextMenusEnabled is True
    assert settings.AreBrowserAcceleratorKeysEnabled is True
    assert settings.AreDevToolsEnabled is False

    # None and empty window objects never raise and return False.
    assert desktop._enable_windows_context_menu(None) is False
    assert desktop._enable_windows_context_menu(SimpleNamespace()) is False


def test_windows_context_menu_reapplies_after_loaded_event_beats_edgechromium(monkeypatch):
    from types import SimpleNamespace
    from pedacito.gui import desktop

    settings = SimpleNamespace(
        AreDefaultContextMenusEnabled=False,
        AreDevToolsEnabled=True,
    )
    init_ev = _FakeWinEvent()
    loaded_ev = _FakeWinEvent()

    # CoreWebView2 is initially None before initialization completes.
    wv2 = SimpleNamespace(
        CoreWebView2=None,
        CoreWebView2InitializationCompleted=init_ev,
    )
    form = SimpleNamespace(webview=wv2)
    win = SimpleNamespace(
        native=form,
        events=SimpleNamespace(loaded=loaded_ev),
    )

    # Ensure we do not touch real webview.platforms.winforms if not needed.
    monkeypatch.setattr(desktop.sys, "platform", "linux")
    assert desktop._enable_windows_context_menu(win) is True
    assert len(init_ev.handlers) == 1
    assert len(loaded_ev.handlers) == 1

    # Simulate edgechromium.on_webview_ready running during CoreWebView2 init
    # and forcing AreDefaultContextMenusEnabled = False.
    wv2.CoreWebView2 = SimpleNamespace(Settings=settings)
    settings.AreDefaultContextMenusEnabled = False
    settings.AreDevToolsEnabled = False
    init_ev.emit(wv2, SimpleNamespace(IsSuccess=True))
    assert settings.AreDefaultContextMenusEnabled is True
    assert settings.AreDevToolsEnabled is False

    # Simulate edgechromium or another hook flipping it back to False before
    # page load finishes: window.events.loaded must restore it and beat it.
    settings.AreDefaultContextMenusEnabled = False
    settings.AreDevToolsEnabled = True
    loaded_ev.emit()
    assert settings.AreDefaultContextMenusEnabled is True
    assert settings.AreDevToolsEnabled is False


def test_windows_context_menu_binds_on_before_show_before_navigation_starting(monkeypatch):
    """Reproduces the real pywebview WinForms lifecycle: window.native is None
    when _enable_windows_context_menu() runs pre-start, becomes populated at
    before_show (before CoreWebView2InitializationCompleted), and must enable
    AreDefaultContextMenusEnabled BEFORE NavigationStarting commits."""
    from types import SimpleNamespace
    from pedacito.gui import desktop

    settings = SimpleNamespace(
        AreDefaultContextMenusEnabled=False,
        AreBrowserAcceleratorKeysEnabled=False,
        AreDevToolsEnabled=True,
    )
    reloads: list[bool] = []
    init_ev = _FakeWinEvent()
    nav_ev = _FakeWinEvent()
    before_show_ev = _FakeWinEvent()
    shown_ev = _FakeWinEvent()
    loaded_ev = _FakeWinEvent()

    # Pre-start: window.native is None (BrowserForm not yet constructed).
    win = SimpleNamespace(
        native=None,
        events=SimpleNamespace(
            before_show=before_show_ev,
            shown=shown_ev,
            loaded=loaded_ev,
        ),
    )

    monkeypatch.setattr(desktop.sys, "platform", "linux")
    assert desktop._enable_windows_context_menu(win) is True
    assert len(before_show_ev.handlers) == 1
    assert len(shown_ev.handlers) == 1
    assert len(loaded_ev.handlers) == 1

    # BrowserForm.__init__ creates EdgeChrome (WebView2) and fires before_show.
    wv2 = SimpleNamespace(
        CoreWebView2=None,
        CoreWebView2InitializationCompleted=init_ev,
        NavigationStarting=nav_ev,
    )
    win.native = SimpleNamespace(browser=SimpleNamespace(webview=wv2))
    before_show_ev.emit()
    assert len(init_ev.handlers) == 1
    assert len(nav_ev.handlers) == 1

    # EdgeChrome.on_webview_ready sets settings=False then our init handler runs
    # synchronously on the UI thread BEFORE NavigationStarting.
    core = SimpleNamespace(Settings=settings, Reload=lambda: reloads.append(True))
    wv2.CoreWebView2 = core
    settings.AreDefaultContextMenusEnabled = False
    settings.AreBrowserAcceleratorKeysEnabled = False
    settings.AreDevToolsEnabled = False
    init_ev.emit(wv2, SimpleNamespace(IsSuccess=True))
    assert settings.AreDefaultContextMenusEnabled is True
    assert settings.AreBrowserAcceleratorKeysEnabled is True
    assert settings.AreDevToolsEnabled is False

    # NavigationStarting sees AreDefaultContextMenusEnabled=True and enforces it.
    nav_ev.emit(wv2, SimpleNamespace())
    assert settings.AreDefaultContextMenusEnabled is True
    assert reloads == []

    # Because context menus were already enabled before NavigationStarting,
    # loaded does NOT trigger a redundant reload.
    loaded_ev.emit()
    assert reloads == []


def test_windows_context_menu_late_loaded_fallback_reloads_once_if_still_disabled(monkeypatch):
    """If an ultra-fast pop-out window missed before_show/init/NavigationStarting
    and still has AreDefaultContextMenusEnabled=False at loaded, a one-shot
    CoreWebView2.Reload() applies the enabled context menu immediately."""
    from types import SimpleNamespace
    from pedacito.gui import desktop

    settings = SimpleNamespace(
        AreDefaultContextMenusEnabled=False,
        AreBrowserAcceleratorKeysEnabled=False,
        AreDevToolsEnabled=True,
    )
    reloads: list[bool] = []
    loaded_ev = _FakeWinEvent()
    core = SimpleNamespace(Settings=settings, Reload=lambda: reloads.append(True))
    wv2 = SimpleNamespace(CoreWebView2=None)
    win = SimpleNamespace(
        native=None,
        events=SimpleNamespace(loaded=loaded_ev),
    )

    monkeypatch.setattr(desktop.sys, "platform", "linux")
    assert desktop._enable_windows_context_menu(win) is True

    # CoreWebView2 appears only after NavigationStarting already ran with False.
    wv2.CoreWebView2 = core
    win.native = SimpleNamespace(webview=wv2)
    loaded_ev.emit()
    assert settings.AreDefaultContextMenusEnabled is True
    assert settings.AreBrowserAcceleratorKeysEnabled is True
    assert settings.AreDevToolsEnabled is False
    assert reloads == [True]

    # A second loaded event (from the reload itself) must not loop.
    settings.AreDefaultContextMenusEnabled = False
    loaded_ev.emit()
    assert reloads == [True]


def test_launch_and_popout_wire_windows_context_menu_on_win32(monkeypatch):
    import types
    from types import SimpleNamespace
    from pedacito.gui import desktop

    wired: list[object] = []
    main_loaded = _FakeWinEvent()
    main_win = SimpleNamespace(id="main", events=SimpleNamespace(loaded=main_loaded))
    pop_win = SimpleNamespace(id="pop", events=SimpleNamespace(loaded=_FakeWinEvent()))

    created: list[SimpleNamespace] = []
    create_kwargs: list[dict] = []

    def fake_create_window(title, url, **kwargs):
        win = main_win if not created else pop_win
        created.append(win)
        create_kwargs.append(dict(kwargs))
        return win

    fake_webview = types.ModuleType("webview")
    fake_webview.windows = [main_win]
    fake_webview.create_window = fake_create_window
    fake_webview.start = lambda cb, win, debug=False: cb(win)

    monkeypatch.setitem(sys.modules, "webview", fake_webview)
    monkeypatch.setattr(desktop, "desktop_available", lambda: (True, ""))
    monkeypatch.setattr(desktop, "drag_drop_handler", lambda _w: [])
    monkeypatch.setattr(
        desktop, "_enable_windows_context_menu",
        lambda w: wired.append(w) or True,
    )

    class DummyServer:
        def serve_forever(self):
            return None

        def shutdown(self):
            return None

        def server_close(self):
            return None

    monkeypatch.setattr(desktop.sys, "platform", "win32")

    # Non-debug launch wires both pre-start (loaded binding) and _on_started,
    # and enables text selection + zoom on the pywebview window.
    assert desktop.launch(DummyServer(), "http://127.0.0.1:9999", debug=False) == "started"
    assert wired == [main_win, main_win]
    assert create_kwargs[-1].get("text_select") is True
    assert create_kwargs[-1].get("zoomable") is True

    # Non-debug popout wires the newly created pop-out window with text_select.
    wired.clear()
    res = desktop.DesktopBridge("http://127.0.0.1:9999", debug=False).popout_window("diff")
    assert res["ok"] is True and res["native"] is True
    assert wired == [pop_win]
    assert create_kwargs[-1].get("text_select") is True
    assert create_kwargs[-1].get("zoomable") is True

    # Debug mode skips Windows context-menu suppression overrides so DevTools stay on.
    wired.clear()
    created.clear()
    assert desktop.launch(DummyServer(), "http://127.0.0.1:9999", debug=True) == "started"
    res_dbg = desktop.DesktopBridge("http://127.0.0.1:9999", debug=True).popout_window("trace")
    assert res_dbg["ok"] is True and res_dbg["native"] is True
    assert wired == []


def test_desktop_icon_path_per_platform():
    from pathlib import Path
    from pedacito.gui import desktop

    win_icon = desktop._desktop_icon_path("win32")
    assert win_icon is not None and win_icon.endswith("pedacito.ico")
    assert Path(win_icon).is_file()
    assert Path(win_icon).read_bytes()[:4] == b"\x00\x00\x01\x00"

    mac_icon = desktop._desktop_icon_path("darwin")
    assert mac_icon is not None and mac_icon.endswith("pedacito.icns")
    assert Path(mac_icon).is_file()
    assert Path(mac_icon).read_bytes()[:4] == b"icns"

    linux_icon = desktop._desktop_icon_path("linux")
    assert linux_icon is not None and linux_icon.endswith("pedacito.png")
    assert Path(linux_icon).is_file()
    assert Path(linux_icon).read_bytes()[:4] == b"\x89PNG"


def test_launch_passes_icon_when_supported_and_omits_when_not(monkeypatch):
    import types
    from pedacito.gui import desktop

    calls = []

    class DummyWin:
        pass

    class DummyServer:
        def serve_forever(self):
            return None

        def shutdown(self):
            return None

        def server_close(self):
            return None

    monkeypatch.setattr(desktop, "drag_drop_handler", lambda _w: [])
    monkeypatch.setattr(desktop, "_enable_windows_context_menu", lambda _w: True)
    monkeypatch.setattr(desktop, "_enable_linux_context_menu", lambda _w: True)

    fake_with_icon = types.SimpleNamespace(
        create_window=lambda *_a, **_kw: DummyWin(),
        start=lambda cb, win, debug=False, icon=None: calls.append(("with", icon)) or cb(win),
    )
    monkeypatch.setitem(sys.modules, "webview", fake_with_icon)
    assert desktop.launch(DummyServer(), "http://127.0.0.1:9999") == "started"
    assert calls[-1] == ("with", desktop._desktop_icon_path())

    fake_without_icon = types.SimpleNamespace(
        create_window=lambda *_a, **_kw: DummyWin(),
        start=lambda cb, win, debug=False: calls.append(("without", debug)) or cb(win),
    )
    monkeypatch.setitem(sys.modules, "webview", fake_without_icon)
    assert desktop.launch(DummyServer(), "http://127.0.0.1:9999") == "started"
    assert calls[-1] == ("without", False)


def test_pyproject_bundles_static_icons():
    from pathlib import Path

    text = Path("pyproject.toml").read_text(encoding="utf-8")
    assert '"static/icons/*"' in text


def test_windows_taskbar_icon_sets_aumid_and_win32_wm_seticon(monkeypatch):
    import ctypes
    from types import SimpleNamespace
    from pedacito.gui import desktop

    aumids: list[str] = []
    sent: list[tuple[int, int, int, int]] = []
    cls_set: list[tuple[int, int, int]] = []

    class FakeSetter:
        argtypes = None
        restype = None

        def __call__(self, val):
            aumids.append(val)
            return 0

    class FakeLoadImage:
        argtypes = None
        restype = None

        def __call__(self, _hinst, path, img_type, cx, cy, flags):
            assert img_type == 1 and (flags & 0x0010)
            return 1001 if cx >= 32 else 1002

    class FakeSendMessage:
        argtypes = None
        restype = None

        def __call__(self, hwnd, msg, wparam, lparam):
            sent.append((hwnd, msg, wparam, lparam))
            return 0

    class FakeSetClassLong:
        argtypes = None
        restype = None

        def __call__(self, hwnd, idx, val):
            cls_set.append((hwnd, idx, val))
            return 0

    fake_shell32 = SimpleNamespace(
        SetCurrentProcessExplicitAppUserModelID=FakeSetter()
    )
    fake_user32 = SimpleNamespace(
        LoadImageW=FakeLoadImage(),
        SendMessageW=FakeSendMessage(),
        SetClassLongPtrW=FakeSetClassLong(),
        GetSystemMetrics=lambda m: 32 if m in (11, 12) else 16,
    )
    monkeypatch.setattr(
        ctypes, "windll", SimpleNamespace(shell32=fake_shell32, user32=fake_user32),
        raising=False,
    )

    icon_path = desktop._desktop_icon_path("win32")
    assert desktop._prepare_desktop_app_identity(icon_path, platform="win32") is True
    assert aumids == [desktop._DESKTOP_APP_ID]

    before_show = _FakeWinEvent()
    shown = _FakeWinEvent()
    win = SimpleNamespace(
        uid="master",
        native=None,
        events=SimpleNamespace(before_show=before_show, shown=shown),
    )
    assert desktop._wire_desktop_taskbar_icon(win, icon_path, platform="win32") is True

    # Simulate BrowserForm creating its Win32 HWND before before_show fires.
    win.native = SimpleNamespace(Handle=SimpleNamespace(ToInt64=lambda: 0xABCD))
    before_show.emit()
    assert (0xABCD, 0x0080, 1, 1001) in sent
    assert (0xABCD, 0x0080, 0, 1002) in sent
    assert (0xABCD, -14, 1001) in cls_set
    assert (0xABCD, -34, 1002) in cls_set


def test_macos_dock_icon_forces_regular_policy_and_refreshes_dock_tile(monkeypatch):
    import types
    from types import SimpleNamespace
    from pedacito.gui import desktop

    events_log: list[tuple] = []

    class FakeDockTile:
        def display(self):
            events_log.append(("dock_display",))

    class FakeNSApp:
        def setActivationPolicy_(self, pol):
            events_log.append(("policy", pol))

        def setApplicationIconImage_(self, img):
            events_log.append(("set_icon", img))

        def dockTile(self):
            return FakeDockTile()

    class FakeNSImageAlloc:
        def initWithContentsOfFile_(self, path):
            events_log.append(("load", path))
            return f"NSImage<{path}>"

    fake_appkit = types.ModuleType("AppKit")
    fake_appkit.NSApplicationActivationPolicyRegular = 0
    fake_appkit.NSApplication = SimpleNamespace(sharedApplication=lambda: FakeNSApp())
    fake_appkit.NSImage = SimpleNamespace(alloc=lambda: FakeNSImageAlloc())
    monkeypatch.setitem(sys.modules, "AppKit", fake_appkit)

    icon_path = desktop._desktop_icon_path("darwin")
    before_show = _FakeWinEvent()
    win = SimpleNamespace(events=SimpleNamespace(before_show=before_show))
    assert desktop._wire_desktop_taskbar_icon(win, icon_path, platform="darwin") is True
    assert ("policy", 0) in events_log
    assert ("load", icon_path) in events_log
    assert ("set_icon", f"NSImage<{icon_path}>") in events_log
    assert ("dock_display",) in events_log


def test_linux_taskbar_icon_writes_xdg_desktop_entry_and_sets_qt_and_gtk_identity(
    tmp_path, monkeypatch
):
    import types
    from types import SimpleNamespace
    from pedacito.gui import desktop

    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg_data"))
    icon_path = desktop._desktop_icon_path("linux")
    assert icon_path is not None

    # 1. Process-level prep writes XDG icon + valid .desktop entry and sets GLib prgname.
    glib_calls: list[tuple] = []
    gtk_calls: list[tuple] = []
    fake_glib = SimpleNamespace(
        set_prgname=lambda v: glib_calls.append(("prgname", v)),
        set_application_name=lambda v: glib_calls.append(("appname", v)),
    )
    fake_gtk_mod = SimpleNamespace(
        Window=SimpleNamespace(
            set_default_icon_from_file=lambda p: gtk_calls.append(("default_icon", p))
        )
    )
    fake_gi = types.ModuleType("gi")
    fake_gi_repo = types.ModuleType("gi.repository")
    fake_gi_repo.GLib = fake_glib
    fake_gi_repo.Gtk = fake_gtk_mod
    monkeypatch.setitem(sys.modules, "gi", fake_gi)
    monkeypatch.setitem(sys.modules, "gi.repository", fake_gi_repo)

    assert desktop._prepare_desktop_app_identity(icon_path, platform="linux") is True
    assert ("prgname", desktop._DESKTOP_APP_ID) in glib_calls
    desktop_file = (
        tmp_path / "xdg_data" / "applications" / f"{desktop._DESKTOP_APP_ID}.desktop"
    )
    copied_icon = (
        tmp_path / "xdg_data" / "icons" / "hicolor" / "256x256" / "apps"
        / f"{desktop._DESKTOP_APP_ID}.png"
    )
    assert desktop_file.is_file()
    assert copied_icon.is_file()
    text = desktop_file.read_text(encoding="utf-8")
    assert "Exec=pedacito gui" in text
    assert f"Icon={copied_icon}" in text
    assert f"StartupWMClass={desktop._DESKTOP_APP_ID}" in text
    assert not desktop._DESKTOP_APP_ID.endswith(".desktop")

    # 2. Qt backend sets QApplication.setDesktopFileName + app/window QIcon on before_show.
    qt_calls: list[tuple] = []

    class FakeQApp:
        def setDesktopFileName(self, name):
            qt_calls.append(("desktop_file", name))

        def setApplicationName(self, name):
            qt_calls.append(("app_name", name))

        def setApplicationDisplayName(self, name):
            qt_calls.append(("display_name", name))

        def setWindowIcon(self, ic):
            qt_calls.append(("app_icon", ic))

    fake_qapp = FakeQApp()
    fake_qtpy = types.ModuleType("qtpy")
    fake_qtpy_w = types.ModuleType("qtpy.QtWidgets")
    fake_qtpy_w.QApplication = SimpleNamespace(instance=lambda: fake_qapp)
    fake_qtpy_g = types.ModuleType("qtpy.QtGui")
    fake_qtpy_g.QIcon = lambda p: f"QIcon<{p}>"
    monkeypatch.setitem(sys.modules, "qtpy", fake_qtpy)
    monkeypatch.setitem(sys.modules, "qtpy.QtWidgets", fake_qtpy_w)
    monkeypatch.setitem(sys.modules, "qtpy.QtGui", fake_qtpy_g)

    qt_win = SimpleNamespace(
        setWindowIcon=lambda ic: qt_calls.append(("win_icon", ic))
    )
    before_show = _FakeWinEvent()
    win_qt = SimpleNamespace(
        uid="master",
        native=None,
        events=SimpleNamespace(before_show=before_show),
    )
    assert desktop._wire_desktop_taskbar_icon(win_qt, icon_path, platform="linux") is True
    win_qt.native = qt_win
    before_show.emit()
    assert ("desktop_file", desktop._DESKTOP_APP_ID) in qt_calls
    assert ("app_icon", f"QIcon<{icon_path}>") in qt_calls
    assert ("win_icon", f"QIcon<{icon_path}>") in qt_calls

    # 3. GTK backend sets wmclass + icon_from_file on the Gtk.ApplicationWindow.
    gtk_win = SimpleNamespace(
        set_wmclass=lambda a, b: gtk_calls.append(("wmclass", a, b)),
        set_icon_from_file=lambda p: gtk_calls.append(("icon", p)),
        set_default_icon_from_file=lambda p: gtk_calls.append(("win_default", p)),
    )
    win_gtk = SimpleNamespace(uid="gtk1", native=gtk_win, events=SimpleNamespace())
    assert desktop._wire_desktop_taskbar_icon(win_gtk, icon_path, platform="linux") is True
    assert ("wmclass", desktop._DESKTOP_APP_ID, "Pedacito") in gtk_calls
    assert ("icon", icon_path) in gtk_calls
    assert ("default_icon", icon_path) in gtk_calls
