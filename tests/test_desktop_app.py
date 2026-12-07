"""WP-8304: the PySide6 desktop shell, its 3-tier launch ladder, and lazy-import contract.

The desktop shell (`pedacito.gui.desktop`) wraps the loopback web GUI in a
native PySide6 (QtWebEngine) window with native file/folder pickers,
drag-and-drop paths and pop-out windows. `PySide6` is strictly optional and
must be imported LAZILY: importing `pedacito`, `pedacito.cli`,
`pedacito.gui.server` and `pedacito.gui.desktop` must never pull `PySide6` (or
the retired `webview`) into `sys.modules`. Everything here runs offline.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

ROOT = Path(__file__).resolve().parents[1]

# Reuse the GUI server fixture (a live loopback server) for the capabilities
# endpoint test.
from test_gui import gui  # noqa: F401, E402


# --- lazy-import contract ------------------------------------------------------

def test_core_imports_never_import_pyside6_or_webview():
    import importlib

    import pedacito  # noqa: F401
    import pedacito.cli  # noqa: F401
    import pedacito.gui.server  # noqa: F401
    import pedacito.deps  # noqa: F401

    assert "PySide6" not in sys.modules
    assert "webview" not in sys.modules
    import pedacito.gui.desktop as desktop_mod  # noqa: F401
    assert "PySide6" not in sys.modules
    assert "webview" not in sys.modules
    importlib.reload(desktop_mod)
    assert "PySide6" not in sys.modules
    assert "webview" not in sys.modules


def test_subprocess_cold_import_never_pulls_pyside6():
    """A fresh interpreter must not load PySide6 (or webview) from any of the
    core modules — the strict lazy-loading contract, checked cold."""
    script = (
        "import sys\n"
        "import pedacito, pedacito.cli, pedacito.gui.server, pedacito.gui.desktop\n"
        "bad = [m for m in sys.modules if m == 'PySide6' or m.startswith('PySide6.')\n"
        "       or m == 'webview']\n"
        "print('LEAK:' + ','.join(bad))\n"
    )
    res = subprocess.run(
        [sys.executable, "-c", script], cwd=str(ROOT),
        capture_output=True, text=True, encoding="utf-8",
        errors="replace", timeout=120,
    )
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == "LEAK:", res.stdout


# --- desktop_available / preflight --------------------------------------------

def test_desktop_available_returns_tuple(monkeypatch):
    from pedacito.gui import desktop as desktop_mod

    monkeypatch.setattr(desktop_mod, "_find_spec", lambda m: False)
    ok, reason = desktop_mod.desktop_available()
    assert ok is False
    assert isinstance(reason, str) and reason
    assert "PySide6" in reason


def test_desktop_available_when_pyside6_present(monkeypatch):
    from pedacito.gui import desktop as desktop_mod

    monkeypatch.setattr(desktop_mod, "_find_spec",
                        lambda m: m == "PySide6.QtWebEngineWidgets")
    ok, reason = desktop_mod.desktop_available()
    assert ok is True
    assert reason == ""


def test_preflight_desktop_requires_pyside6(monkeypatch):
    from pedacito.gui import desktop as desktop_mod

    monkeypatch.setattr(desktop_mod, "_find_spec", lambda m: False)
    ok, reason = desktop_mod.preflight_desktop()
    assert ok is False and "PySide6" in reason


# --- DesktopBridge -------------------------------------------------------------

def test_bridge_capabilities():
    from pedacito.gui.desktop import DesktopBridge

    caps = DesktopBridge().get_capabilities()
    assert caps == {"desktop": True, "native_pickers": True,
                    "drag_drop_paths": True, "popouts": True}


def test_bridge_pick_folder_without_pyside6(monkeypatch):
    from pedacito.gui.desktop import DesktopBridge

    monkeypatch.setattr("pedacito.gui.desktop._find_spec", lambda m: False)
    assert DesktopBridge().pick_folder("/tmp") is None


def test_bridge_pick_files_without_pyside6(monkeypatch):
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


def test_popout_allowlist_is_exactly_agent_diff_trace():
    from pedacito.gui import desktop as desktop_mod

    assert desktop_mod._POPOUT_VIEWS == ("agent", "diff", "trace")


# --- drag-and-drop path validation ---------------------------------------------

def test_validate_drop_paths(tmp_path):
    from pedacito.gui.desktop import validate_drop_paths

    a = tmp_path / "a.txt"
    a.write_text("x", encoding="utf-8")
    resolved = validate_drop_paths([str(a), str(tmp_path / "sub" / ".." / "a.txt"),
                                    str(a)])
    assert resolved == [str(a.resolve())]


def test_validate_drop_paths_drops_empty_entries():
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


# --- close_windows -------------------------------------------------------------

def test_close_windows_closes_registered_windows(monkeypatch):
    from types import SimpleNamespace
    from pedacito.gui import desktop

    destroyed: list[str] = []
    desktop._WINDOWS[:] = [
        SimpleNamespace(close=lambda: destroyed.append("main")),
        SimpleNamespace(close=lambda: destroyed.append("popout")),
    ]
    try:
        assert desktop.close_windows() == 2
        assert destroyed == ["main", "popout"]
        assert desktop._WINDOWS == []
    finally:
        desktop._WINDOWS[:] = []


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


def test_shutdown_server_closes_bus_before_server_shutdown(monkeypatch):
    """The clean-exit path must close the SSE bus BEFORE ``server.shutdown()``,
    so an in-flight keep-alive/SSE connection cannot wedge the accept loop."""
    from pedacito.gui import server
    from pedacito.gui.core import Bus

    order: list[str] = []
    bus = Bus()
    real_close = bus.close

    def tracked_close():
        order.append("bus_close")
        real_close()

    bus.close = tracked_close  # type: ignore[method-assign]
    monkeypatch.setattr(server.STATE, "bus", bus)
    monkeypatch.setattr(server, "DESKTOP_ACTIVE", False)

    class _FakeServer:
        def shutdown(self):
            order.append("shutdown")

    monkeypatch.setattr(server, "_SERVER", _FakeServer())

    server.shutdown_server()   # must return promptly, without hanging
    assert order == ["bus_close", "shutdown"]


def _install_fake_pyside6(monkeypatch, invoke_record):
    """Register fake PySide6 modules so `close_windows` can reach its
    `QMetaObject.invokeMethod` path without the real (optional) Qt binding."""
    from types import SimpleNamespace

    core = SimpleNamespace(
        QMetaObject=SimpleNamespace(
            invokeMethod=lambda *a, **k: (invoke_record.append(a), True)[1]),
        Qt=SimpleNamespace(QueuedConnection=3),
    )
    widgets = SimpleNamespace(
        QApplication=SimpleNamespace(
            instance=lambda: SimpleNamespace(quit=lambda: None)),
    )
    monkeypatch.setitem(
        sys.modules, "PySide6",
        SimpleNamespace(__path__=[], __spec__=SimpleNamespace(name="PySide6")))
    monkeypatch.setitem(sys.modules, "PySide6.QtCore", core)
    monkeypatch.setitem(sys.modules, "PySide6.QtWidgets", widgets)


def test_close_windows_marshals_onto_qt_main_thread_from_worker(monkeypatch):
    """A worker-thread `close_windows()` must queue the teardown onto the Qt
    main thread via `QMetaObject.invokeMethod(..., QueuedConnection)` and never
    call `win.close()` directly from the wrong thread."""
    import threading
    from types import SimpleNamespace
    from pedacito.gui import desktop

    invoke: list[tuple] = []
    _install_fake_pyside6(monkeypatch, invoke)

    closed: list[str] = []
    win = SimpleNamespace(close=lambda: closed.append("main"))
    desktop._WINDOWS[:] = [win]
    desktop._SHUTDOWN_BRIDGE = SimpleNamespace()
    desktop._QT_MAIN_THREAD = threading.Thread(name="qt-main")
    try:
        assert desktop.close_windows() == 0
        assert closed == []                     # never closed off-thread
        assert len(invoke) == 1
        args = invoke[0]
        assert args[0] is desktop._SHUTDOWN_BRIDGE
        assert args[1] == "close_all"
        assert args[2] == 3                     # Qt.QueuedConnection
    finally:
        desktop._WINDOWS[:] = []
        desktop._SHUTDOWN_BRIDGE = None
        desktop._QT_MAIN_THREAD = None


def test_close_windows_falls_back_to_direct_close_without_bridge(monkeypatch):
    """With no running Qt main thread (no shutdown bridge), plain mock windows
    are closed directly — the unit-test / no-native-shell path."""
    from types import SimpleNamespace
    from pedacito.gui import desktop

    invoke: list[tuple] = []
    _install_fake_pyside6(monkeypatch, invoke)

    closed: list[str] = []
    desktop._WINDOWS[:] = [
        SimpleNamespace(close=lambda: closed.append("main")),
        SimpleNamespace(close=lambda: closed.append("popout")),
    ]
    desktop._SHUTDOWN_BRIDGE = None
    desktop._QT_MAIN_THREAD = None
    try:
        assert desktop.close_windows() == 2
        assert closed == ["main", "popout"]
        assert desktop._WINDOWS == []
        assert invoke == []
    finally:
        desktop._WINDOWS[:] = []
        desktop._SHUTDOWN_BRIDGE = None
        desktop._QT_MAIN_THREAD = None



# --- context menu: DevTools suppressed -----------------------------------------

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
        if act_id in ("Cut", "Copy", "Paste", "SelectAll", "InspectElement",
                      "ViewSource"):
            return SimpleNamespace(name=act_id)
        return None


class _FakeWebEngineView:
    def __init__(self) -> None:
        self._policy = 0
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


def test_native_context_menu_exposes_edit_actions_without_devtools():
    from pedacito.gui import desktop

    view = _FakeWebEngineView()
    assert desktop._enable_native_context_menu(view) is True
    assert view.contextMenuPolicy() == 3
    assert len(view.customContextMenuRequested.slots) == 1

    actions = view.customContextMenuRequested.slots[0]((10, 20))
    names = [a.name for a in actions]
    assert names == ["Cut", "Copy", "Paste", "SelectAll"]
    assert "InspectElement" not in names and "ViewSource" not in names
    assert view.shown_menus == [["Cut", "Copy", "Paste", "SelectAll"]]


def test_native_context_menu_handles_none_and_debug():
    from types import SimpleNamespace
    from pedacito.gui import desktop

    assert desktop._enable_native_context_menu(None) is False
    assert desktop._enable_native_context_menu(SimpleNamespace()) is False
    assert desktop._enable_native_context_menu(SimpleNamespace(), debug=True) is True


def test_is_devtools_action():
    from pedacito.gui import desktop

    assert desktop._is_devtools_action("InspectElement") is True
    assert desktop._is_devtools_action("ViewSource") is True
    assert desktop._is_devtools_action("Cut") is False
    assert desktop._is_devtools_action("Copy") is False
    assert desktop._is_devtools_action(SimpleNamespace(name="InspectElement")) is True


# --- OS taskbar / dock identity ------------------------------------------------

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


def test_prepare_desktop_identity_sets_windows_aumid(monkeypatch):
    import ctypes
    from types import SimpleNamespace
    from pedacito.gui import desktop

    aumids: list[str] = []

    class FakeSetter:
        argtypes = None
        restype = None

        def __call__(self, val):
            aumids.append(val)
            return 0

    fake_shell32 = SimpleNamespace(
        SetCurrentProcessExplicitAppUserModelID=FakeSetter())
    monkeypatch.setattr(ctypes, "windll",
                        SimpleNamespace(shell32=fake_shell32), raising=False)

    icon_path = desktop._desktop_icon_path("win32")
    assert desktop._prepare_desktop_app_identity(icon_path, platform="win32") is True
    assert aumids == [desktop._DESKTOP_APP_ID]


def test_prepare_desktop_identity_writes_linux_desktop_entry(tmp_path, monkeypatch):
    from pedacito.gui import desktop

    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg_data"))
    icon_path = desktop._desktop_icon_path("linux")
    assert icon_path is not None
    assert desktop._prepare_desktop_app_identity(icon_path, platform="linux") is True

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


# --- XDG desktop-file detection (portal warning) -------------------------------

def test_desktop_file_installed_false_when_missing(tmp_path, monkeypatch):
    from pathlib import Path
    from pedacito.gui import desktop

    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg_home"))
    monkeypatch.setenv("XDG_DATA_DIRS",
                       str(tmp_path / "sys1") + ":" + str(tmp_path / "sys2"))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "home"))
    assert desktop._desktop_file_installed(desktop._DESKTOP_APP_ID) is False


def test_desktop_file_installed_true_in_user_data_home(tmp_path, monkeypatch):
    from pathlib import Path
    from pedacito.gui import desktop

    xdg = tmp_path / "xdg_home"
    monkeypatch.setenv("XDG_DATA_HOME", str(xdg))
    monkeypatch.setenv("XDG_DATA_DIRS", str(tmp_path / "sys1"))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "home"))
    (xdg / "applications").mkdir(parents=True)
    (xdg / "applications" / f"{desktop._DESKTOP_APP_ID}.desktop").write_text(
        "x", encoding="utf-8")
    assert desktop._desktop_file_installed(desktop._DESKTOP_APP_ID) is True


def test_desktop_file_installed_true_in_xdg_data_dirs(tmp_path, monkeypatch):
    from pathlib import Path
    from pedacito.gui import desktop

    sys1 = tmp_path / "sys1"
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg_home"))
    monkeypatch.setenv("XDG_DATA_DIRS", str(sys1))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "home"))
    (sys1 / "applications").mkdir(parents=True)
    (sys1 / "applications" / f"{desktop._DESKTOP_APP_ID}.desktop").write_text(
        "x", encoding="utf-8")
    assert desktop._desktop_file_installed(desktop._DESKTOP_APP_ID) is True


def test_apply_desktop_file_name_skips_on_linux_without_desktop_file(monkeypatch):
    from types import SimpleNamespace
    from pedacito.gui import desktop

    monkeypatch.setattr(desktop.sys, "platform", "linux")
    monkeypatch.setattr(desktop, "_desktop_file_installed", lambda app_id: False)
    called: list[str] = []
    app = SimpleNamespace(setDesktopFileName=lambda v: called.append(v))
    desktop._apply_desktop_file_name(app)
    assert called == []


def test_apply_desktop_file_name_calls_on_linux_with_desktop_file(monkeypatch):
    from types import SimpleNamespace
    from pedacito.gui import desktop

    monkeypatch.setattr(desktop.sys, "platform", "linux")
    monkeypatch.setattr(desktop, "_desktop_file_installed", lambda app_id: True)
    called: list[str] = []
    app = SimpleNamespace(setDesktopFileName=lambda v: called.append(v))
    desktop._apply_desktop_file_name(app)
    assert called == [desktop._DESKTOP_APP_ID]


def test_apply_desktop_file_name_calls_on_non_linux(monkeypatch):
    from types import SimpleNamespace
    from pedacito.gui import desktop

    monkeypatch.setattr(desktop.sys, "platform", "darwin")
    monkeypatch.setattr(desktop, "_desktop_file_installed", lambda app_id: False)
    called: list[str] = []
    app = SimpleNamespace(setDesktopFileName=lambda v: called.append(v))
    desktop._apply_desktop_file_name(app)
    assert called == [desktop._DESKTOP_APP_ID]


def test_apply_desktop_file_name_noop_without_setter():
    from types import SimpleNamespace
    from pedacito.gui import desktop

    desktop._apply_desktop_file_name(SimpleNamespace())  # no setDesktopFileName



# --- 3-tier launch ladder ------------------------------------------------------

class _DummyServer:
    def serve_forever(self):
        return None

    def shutdown(self):
        return None

    def server_close(self):
        return None


def test_tier1_launch_uses_native_shell(monkeypatch):
    from pedacito.gui import desktop

    calls: list[tuple] = []
    monkeypatch.setattr(desktop, "_run_native_shell",
                        lambda server, url, debug=False, icon_path=None:
                        calls.append((url, debug)) or "started")
    assert desktop.launch(_DummyServer(), "http://127.0.0.1:9999", debug=False) \
        == "started"
    assert calls == [("http://127.0.0.1:9999", False)]


def test_tier1_launch_reports_failure(monkeypatch):
    from pedacito.gui import desktop

    monkeypatch.setattr(desktop, "_run_native_shell", lambda *a, **k: "failed")
    assert desktop.launch(_DummyServer(), "http://127.0.0.1:9999") == "failed"


def test_launch_desktop_tier1_native(monkeypatch):
    from pedacito.gui import desktop

    monkeypatch.setattr(desktop, "desktop_available", lambda: (True, ""))
    monkeypatch.setattr(desktop, "launch",
                        lambda *a, **k: "started")
    result = desktop.launch_desktop(_DummyServer(), "http://127.0.0.1:9999")
    assert result == {"tier": 1, "native": True, "opened": True,
                      "blocking": True, "reason": "", "browser": None}


def test_tier2_find_app_mode_browser_linux(monkeypatch):
    from pedacito.gui import desktop

    monkeypatch.setattr(desktop.sys, "platform", "linux")
    monkeypatch.setattr(desktop.shutil, "which",
                        lambda name: "/usr/bin/chromium"
                        if name == "chromium" else None)
    assert desktop.find_app_mode_browser() == "/usr/bin/chromium"


def test_tier2_find_app_mode_browser_none(monkeypatch):
    from pedacito.gui import desktop

    monkeypatch.setattr(desktop.sys, "platform", "linux")
    monkeypatch.setattr(desktop.shutil, "which", lambda name: None)
    assert desktop.find_app_mode_browser() is None


def test_tier2_find_app_mode_browser_macos(monkeypatch):
    from pedacito.gui import desktop

    monkeypatch.setattr(desktop.sys, "platform", "darwin")

    def fake_isfile(path):
        return path == "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"

    monkeypatch.setattr(desktop.os.path, "isfile", fake_isfile)
    assert desktop.find_app_mode_browser() == \
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"


def test_tier2_launch_app_mode_shell_false(monkeypatch):
    from pedacito.gui import desktop

    spawned: list[tuple] = []

    class _FakePopen:
        def __init__(self, argv, **kwargs):
            spawned.append((argv, kwargs))

    monkeypatch.setattr(desktop.subprocess, "Popen", _FakePopen)
    assert desktop.launch_app_mode("http://127.0.0.1:8756/",
                                   browser="/usr/bin/chromium") is True
    argv, kwargs = spawned[0]
    assert argv == ["/usr/bin/chromium", "--app=http://127.0.0.1:8756/"]
    assert kwargs["shell"] is False


def test_tier2_launch_app_mode_no_browser(monkeypatch):
    from pedacito.gui import desktop

    monkeypatch.setattr(desktop, "find_app_mode_browser", lambda: None)
    assert desktop.launch_app_mode("http://127.0.0.1:8756/") is False


def test_tier2_launch_app_mode_refuses_non_loopback_url(monkeypatch):
    from pedacito.gui import desktop

    spawned: list[tuple] = []
    monkeypatch.setattr(desktop.subprocess, "Popen",
                        lambda *a, **k: spawned.append((a, k)))
    for url in ("http://example.com/", "https://192.168.1.10:8756/",
                "file:///etc/passwd", "javascript:alert(1)", "",
                "http://127.0.0.1.evil.example/"):
        assert desktop.launch_app_mode(url, browser="/usr/bin/chromium") is False
    assert spawned == []


def test_is_loopback_url_accepts_loopback_hosts():
    from pedacito.gui import desktop

    for url in ("http://127.0.0.1:8756/", "http://localhost:8756/",
                "https://[::1]:8756/", "HTTP://127.0.0.1:8756/x"):
        assert desktop._is_loopback_url(url) is True, url
    for url in ("http://example.com/", "ftp://127.0.0.1/", "not a url",
                "http://[::2]/"):
        assert desktop._is_loopback_url(url) is False, url


def test_launch_desktop_tier2_app_mode(monkeypatch):
    from pedacito.gui import desktop

    monkeypatch.setattr(desktop, "desktop_available",
                        lambda: (False, "PySide6 not installed"))
    monkeypatch.setattr(desktop, "find_app_mode_browser",
                        lambda: "/usr/bin/chromium")
    monkeypatch.setattr(desktop, "launch_app_mode",
                        lambda url, browser=None: True)
    result = desktop.launch_desktop(_DummyServer(), "http://127.0.0.1:9999")
    assert result == {"tier": 2, "native": False, "opened": True,
                      "blocking": False, "reason": "", "browser": "/usr/bin/chromium"}


def test_launch_desktop_tier3_no_browser(monkeypatch):
    from pedacito.gui import desktop

    monkeypatch.setattr(desktop, "desktop_available",
                        lambda: (False, "PySide6 not installed"))
    monkeypatch.setattr(desktop, "find_app_mode_browser", lambda: None)
    result = desktop.launch_desktop(_DummyServer(), "http://127.0.0.1:9999")
    assert result["tier"] == 3
    assert result["native"] is False
    assert result["opened"] is False
    assert result["blocking"] is False
    assert "PySide6" in result["reason"]


def test_launch_desktop_tier3_explicit_browser(monkeypatch):
    from pedacito.gui import desktop

    result = desktop.launch_desktop(_DummyServer(), "http://127.0.0.1:9999",
                                    browser_only=True)
    assert result["tier"] == 3
    assert result["opened"] is False
    assert result["reason"] == "explicit --browser"


def test_launch_desktop_tier1_failed_falls_through(monkeypatch):
    from pedacito.gui import desktop

    monkeypatch.setattr(desktop, "desktop_available", lambda: (True, ""))
    monkeypatch.setattr(desktop, "launch", lambda *a, **k: "failed")
    monkeypatch.setattr(desktop, "last_launch_error",
                        lambda: "Qt failed to initialise")
    monkeypatch.setattr(desktop, "find_app_mode_browser", lambda: None)
    result = desktop.launch_desktop(_DummyServer(), "http://127.0.0.1:9999")
    assert result["tier"] == 3
    assert result["reason"] == "Qt failed to initialise"


# --- pywebview retirement ------------------------------------------------------

def test_pywebview_is_retired_from_pyproject_and_deps():
    import tomllib

    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert "pywebview" not in pyproject
    assert "desktop-qt" not in pyproject
    assert "desktop-gtk" not in pyproject
    optional = tomllib.loads(pyproject)["project"]["optional-dependencies"]
    assert optional["desktop"] == ["PySide6>=6.7"]

    deps_src = (ROOT / "pedacito" / "deps.py").read_text(encoding="utf-8")
    assert "pywebview" not in deps_src
    assert "desktop-qt" not in deps_src
    assert "desktop-gtk" not in deps_src


def test_desktop_extra_spec_is_pyside6():
    from pedacito import deps

    assert "desktop-qt" not in deps.EXTRAS
    assert "desktop-gtk" not in deps.EXTRAS
    assert deps._EXTRA_SPECS["desktop"] == ("PySide6>=6.7",)
    assert deps._EXTRA_MODULES["desktop"] == (
        "PySide6", "PySide6.QtWebEngineWidgets")
    assert deps._EXTRA_VERSION_DIST["desktop"] == "PySide6"
