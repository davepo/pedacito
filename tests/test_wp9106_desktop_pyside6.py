"""WP-9106: Real PySide6 6.12.1 contract, runtime & wargame tests for pedacito.gui.desktop.

Runs with REAL PySide6 (``QT_QPA_PLATFORM=offscreen``) when PySide6 is installed
and skips Qt-dependent tests cleanly in environments without the ``desktop`` extra.
"""

from __future__ import annotations

import http.client
import os
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from pedacito.gui import core as gui_core  # noqa: E402
from pedacito.gui import desktop as desktop_mod  # noqa: E402
from pedacito.gui import jobs as gui_jobs  # noqa: E402
from pedacito.gui import server as gui_server  # noqa: E402
from pedacito.local_server import LocalHTTPServer  # noqa: E402

_HAS_PYSIDE6 = desktop_mod.desktop_available()[0]
requires_pyside6 = pytest.mark.skipif(
    not _HAS_PYSIDE6,
    reason="PySide6 desktop extra is not installed in this environment",
)


def _qt_app():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    desktop_mod._configure_qtwebengine_env()
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None:
        app = QApplication(sys.argv[:1])
    return app


def _reset_desktop_globals():
    desktop_mod._WINDOWS.clear()
    desktop_mod._SHUTDOWN_BRIDGE = None
    desktop_mod._QT_MAIN_THREAD = None
    desktop_mod._QT_LOOP_RUNNING = False
    desktop_mod._ACTIVE_BRIDGE = None
    desktop_mod._ACTIVE_CAPABILITIES = None
    desktop_mod._ACTIVE_BROWSER_PROFILE = None
    desktop_mod._cancel_pending_main_thread_tasks()


def _teardown_view(app, win, view=None, page=None):
    if view is not None:
        try:
            view.stop()
        except Exception:
            pass
    if page is not None:
        try:
            page.deleteLater()
        except Exception:
            pass
    if win is not None:
        try:
            win.close()
        except Exception:
            pass
    app.processEvents()


def _pump_until(app, predicate, timeout_s: float = 4.0) -> bool:
    """Pump the Qt event loop until `predicate()` is truthy or timeout expires."""
    deadline = time.monotonic() + timeout_s
    while not predicate() and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.01)
    app.processEvents()
    return bool(predicate())


def _exec_with_timeout(app, timeout_ms: int = 4000):
    from PySide6.QtCore import QTimer

    watchdog = QTimer()
    watchdog.setSingleShot(True)
    watchdog.timeout.connect(app.quit)
    watchdog.start(timeout_ms)
    try:
        app.exec()
    finally:
        watchdog.stop()


# --------------------------------------------------------------------------- #
# 1. Qt6 strict-enum context menu & Wayland QMainWindow parenting
# --------------------------------------------------------------------------- #

@requires_pyside6
def test_real_pyside6_context_menu_strict_enum_and_wayland_parenting(monkeypatch):
    from PySide6.QtCore import QPoint, Qt
    from PySide6.QtWidgets import QMainWindow, QMenu
    from PySide6.QtWebEngineWidgets import QWebEngineView

    app = _qt_app()
    win = QMainWindow()
    view = QWebEngineView(win)
    win.setCentralWidget(view)

    try:
        policy = desktop_mod._resolve_custom_context_menu_policy(view)
        assert policy is Qt.ContextMenuPolicy.CustomContextMenu
        assert type(policy) is not int

        assert desktop_mod._enable_native_context_menu(view, debug=False) is True
        assert view.contextMenuPolicy() == Qt.ContextMenuPolicy.CustomContextMenu

        captured: list[dict] = []

        class _TestMenu(QMenu):
            def exec(self, pos=None):  # noqa: A003
                captured.append({
                    "parent": self.parent(),
                    "actions": [a.text() for a in self.actions() if not a.isSeparator()],
                    "pos": pos,
                })
                return None

        monkeypatch.setattr(desktop_mod, "_qt_menu_class", lambda: _TestMenu)
        actions = view._pedacito_context_menu_cb(QPoint(12, 16))
        assert len(actions) == 4
        assert len(captured) == 1
        assert captured[0]["parent"] is win
        joined = [t.lower() for t in captured[0]["actions"]]
        assert any("cut" in t for t in joined)
        assert any("copy" in t for t in joined)
        assert any("paste" in t for t in joined)
        assert any("select" in t for t in joined)
        assert not any("inspect" in t or "source" in t for t in joined)
    finally:
        _teardown_view(app, win, view)


# --------------------------------------------------------------------------- #
# 2. createWindow / acceptNavigationRequest + W054 popout close & reopen
# --------------------------------------------------------------------------- #

@requires_pyside6
def test_real_desktop_page_links_mailto_and_w054_popout_close_reopen(monkeypatch):
    from pedacito import instance_ui
    from PySide6.QtCore import QUrl
    from PySide6.QtGui import QDesktopServices
    from PySide6.QtWebEngineCore import QWebEnginePage
    from PySide6.QtWebEngineWidgets import QWebEngineView
    from PySide6.QtWidgets import QMainWindow

    app = _qt_app()
    _reset_desktop_globals()
    opened_external: list[str] = []
    monkeypatch.setattr(
        QDesktopServices, "openUrl",
        lambda u: (opened_external.append(u.toString()), True)[1],
    )

    win = QMainWindow()
    view = QWebEngineView(win)
    win.setCentralWidget(view)
    page_cls = desktop_mod._desktop_page_class(False, expected_port=8765)
    page = page_cls(view)
    view.setPage(page)

    try:
        nav_click = QWebEnginePage.NavigationType.NavigationTypeLinkClicked
        # External https and mailto are opened via OS handler, never in-page.
        assert page.acceptNavigationRequest(
            QUrl("mailto:contact@pedacito.dev"), nav_click, True) is False
        assert page.acceptNavigationRequest(
            QUrl("https://example.com/docs"), nav_click, True) is False
        assert opened_external == [
            "mailto:contact@pedacito.dev",
            "https://example.com/docs",
        ]

        # Loopback preview stays allowed in-page.
        assert page.acceptNavigationRequest(
            QUrl("http://127.0.0.1:8765/preview/app.html"), nav_click, True) is True

        # createWindow + external target does NOT open a popout QMainWindow.
        helper_ext = page.createWindow(QWebEnginePage.WebWindowType.WebBrowserTab)
        assert helper_ext is not None
        assert helper_ext.acceptNavigationRequest(
            QUrl("https://example.org/help"), nav_click, True) is False
        assert opened_external[-1] == "https://example.org/help"
        assert desktop_mod._WINDOWS == []

        # W054: open loopback preview popout, close it, verify destroyed removes
        # stale handle from _WINDOWS, then reopen cleanly.
        helper1 = page.createWindow(QWebEnginePage.WebWindowType.WebBrowserTab)
        assert helper1.acceptNavigationRequest(
            QUrl("http://127.0.0.1:8765/preview/index.html"), nav_click, True) is False
        assert len(desktop_mod._WINDOWS) == 1
        pop1 = desktop_mod._WINDOWS[0]
        assert pop1.windowTitle() == f"Pedacito · Preview — {instance_ui.label()}"
        pop1.close()
        app.processEvents()
        assert desktop_mod._WINDOWS == []

        # Reopen runner preview popout cleanly.
        helper2 = page.createWindow(QWebEnginePage.WebWindowType.WebBrowserTab)
        assert helper2.acceptNavigationRequest(
            QUrl("http://127.0.0.1:8765/api/runner/preview/dist/index.html"),
            nav_click, True) is False
        assert len(desktop_mod._WINDOWS) == 1
        pop2 = desktop_mod._WINDOWS[0]
        assert pop2.windowTitle() == f"Pedacito · App Preview — {instance_ui.label()}"
        pop2.close()
        app.processEvents()
        assert desktop_mod._WINDOWS == []
    finally:
        _teardown_view(app, win, view, page)
        _reset_desktop_globals()


# --------------------------------------------------------------------------- #
# 3. downloadRequested cancel-then-retry (I5 / W086)
# --------------------------------------------------------------------------- #

@requires_pyside6
def test_real_download_requested_cancel_then_retry_saves_one_file(tmp_path, monkeypatch):
    from PySide6.QtCore import QUrl
    from PySide6.QtWebEngineWidgets import QWebEngineView
    from PySide6.QtWidgets import QFileDialog, QMainWindow

    app = _qt_app()
    _reset_desktop_globals()
    out_dir = tmp_path / "exports"
    out_dir.mkdir()
    target = out_dir / "session-export.md"

    win = QMainWindow()
    desktop_mod._register_window(win)
    view = QWebEngineView(win)
    win.setCentralWidget(view)
    page = desktop_mod._install_desktop_page(view, debug=False, expected_port=8765)
    assert page is not None

    dialog_calls: list[dict] = []

    def fake_get_save_file_name(parent, caption, initial_path, file_filter):
        idx = len(dialog_calls)
        dialog_calls.append({
            "parent": parent,
            "caption": caption,
            "initial_path": initial_path,
            "filter": file_filter,
        })
        if idx == 0:
            return ("", "")  # First dialog cancelled (I5)
        return (str(target), "Markdown (*.md)")

    monkeypatch.setattr(QFileDialog, "getSaveFileName", fake_get_save_file_name)

    orig_handle = desktop_mod._handle_download_request
    dl_done = threading.Event()

    def tracked_handle(dl):
        accepted = orig_handle(dl)
        if accepted:
            dl.isFinishedChanged.connect(
                lambda: dl_done.set() if dl.isFinished() else None
            )
        return accepted

    profile = page.profile()
    try:
        profile.downloadRequested.disconnect()
    except Exception:
        pass
    profile._pedacito_download_connected = False
    monkeypatch.setattr(desktop_mod, "_handle_download_request", tracked_handle)
    desktop_mod._connect_profile_downloads(profile)

    try:
        html_doc = r"""
        <html><body><script>
        function triggerExport() {
          const blob = new Blob(
            ["# Session Export\n\nbranch: main\nkey: [REDACTED]\n"],
            {type: "text/markdown;charset=utf-8"}
          );
          const url = URL.createObjectURL(blob);
          const a = document.createElement("a");
          a.href = url;
          a.download = "session-export.md";
          document.body.appendChild(a);
          a.click();
          a.remove();
        }
        </script></body></html>
        """

        loaded = threading.Event()
        page.loadFinished.connect(lambda _ok: loaded.set())
        page.setHtml(html_doc, QUrl("http://127.0.0.1:8765/"))
        assert _pump_until(app, loaded.is_set, timeout_s=4.0)

        page.runJavaScript("triggerExport();")
        assert _pump_until(app, lambda: len(dialog_calls) >= 1, timeout_s=4.0)
        assert not target.exists()

        page.runJavaScript("triggerExport();")
        assert _pump_until(app, dl_done.is_set, timeout_s=4.0)

        assert len(dialog_calls) == 2
        assert dialog_calls[0]["parent"] is win
        assert dialog_calls[1]["parent"] is win
        assert dialog_calls[0]["initial_path"].endswith("session-export.md")

        saved_files = list(out_dir.iterdir())
        assert saved_files == [target]
        text = target.read_text(encoding="utf-8")
        assert "# Session Export" in text
        assert "[REDACTED]" in text
        assert "sk-" not in text
    finally:
        try:
            profile.downloadRequested.disconnect()
        except Exception:
            pass
        profile._pedacito_download_connected = False
        _teardown_view(app, win, view, page)
        _reset_desktop_globals()


# --------------------------------------------------------------------------- #
# 4. featurePermissionRequested loopback-only MediaAudioCapture / Notifications
# --------------------------------------------------------------------------- #

@requires_pyside6
def test_real_feature_permission_loopback_allow_and_external_deny(monkeypatch):
    from PySide6.QtCore import QUrl
    from PySide6.QtWebEngineCore import QWebEnginePage
    from PySide6.QtWebEngineWidgets import QWebEngineView
    from PySide6.QtWidgets import QMainWindow

    app = _qt_app()
    win = QMainWindow()
    view = QWebEngineView(win)
    win.setCentralWidget(view)
    page_cls = desktop_mod._desktop_page_class(False, expected_port=8765)
    page = page_cls(view)
    view.setPage(page)

    decisions: list[tuple[str, object, object]] = []
    orig_set = page.setFeaturePermission

    def spy_set(origin, feat, policy):
        decisions.append((origin.toString(), feat, policy))
        return orig_set(origin, feat, policy)

    monkeypatch.setattr(page, "setFeaturePermission", spy_set)

    try:
        grant = QWebEnginePage.PermissionPolicy.PermissionGrantedByUser
        deny = QWebEnginePage.PermissionPolicy.PermissionDeniedByUser

        page.featurePermissionRequested.emit(
            QUrl("http://127.0.0.1:8765/"),
            QWebEnginePage.Feature.MediaAudioCapture,
        )
        page.featurePermissionRequested.emit(
            QUrl("http://localhost:8765/"),
            QWebEnginePage.Feature.Notifications,
        )
        page.featurePermissionRequested.emit(
            QUrl("https://evil.example/"),
            QWebEnginePage.Feature.MediaAudioCapture,
        )
        page.featurePermissionRequested.emit(
            QUrl("http://127.0.0.1:9999/"),
            QWebEnginePage.Feature.MediaAudioCapture,
        )
        page.featurePermissionRequested.emit(
            QUrl("http://127.0.0.1:8765/"),
            QWebEnginePage.Feature.Geolocation,
        )

        assert decisions[0] == (
            "http://127.0.0.1:8765/",
            QWebEnginePage.Feature.MediaAudioCapture,
            grant,
        )
        assert decisions[1] == (
            "http://localhost:8765/",
            QWebEnginePage.Feature.Notifications,
            grant,
        )
        assert decisions[2][2] == deny
        assert decisions[3][2] == deny
        assert decisions[4][2] == deny

        # Also verify real Notification.requestPermission() resolves 'granted' on loopback.
        loaded = threading.Event()
        page.loadFinished.connect(lambda _ok: loaded.set())
        page.setHtml(
            "<script>Notification.requestPermission().then(p => { window._perm = p; });</script>",
            QUrl("http://127.0.0.1:8765/"),
        )
        assert _pump_until(app, loaded.is_set, timeout_s=4.0)

        js_res: list[object] = []

        def check_perm():
            page.runJavaScript("window._perm", lambda v: js_res.append(v) if v else None)
            return bool(js_res)

        assert _pump_until(app, check_perm, timeout_s=3.0)
        assert js_res[-1] == "granted"
    finally:
        _teardown_view(app, win, view, page)


# --------------------------------------------------------------------------- #
# 5. DesktopBridge QWebChannel + main-thread marshalling + capabilities
# --------------------------------------------------------------------------- #

@requires_pyside6
def test_real_qwebchannel_bridge_and_main_thread_marshalling(tmp_path, monkeypatch):
    from PySide6.QtWebEngineWidgets import QWebEngineView
    from PySide6.QtWidgets import QFileDialog, QMainWindow

    app = _qt_app()
    _reset_desktop_globals()

    win = QMainWindow()
    desktop_mod._register_window(win)
    desktop_mod._SHUTDOWN_BRIDGE = desktop_mod._make_shutdown_bridge()
    desktop_mod._QT_MAIN_THREAD = threading.current_thread()
    bridge = desktop_mod.DesktopBridge(base_url="http://127.0.0.1:8765")
    desktop_mod._ACTIVE_BRIDGE = bridge

    view = QWebEngineView(win)
    win.setCentralWidget(view)
    page = desktop_mod._install_desktop_page(
        view, debug=False, expected_port=8765, bridge=bridge)
    assert page is not None
    ch = page.webChannel()
    assert ch is not None
    assert "DesktopBridge" in ch.registeredObjects()

    recorded: list[tuple[str, threading.Thread, object]] = []

    def fake_existing_dir(parent, caption, directory):
        recorded.append(("folder", threading.current_thread(), parent))
        return str(tmp_path)

    def fake_open_file(parent, caption, directory):
        recorded.append(("file", threading.current_thread(), parent))
        return (str(tmp_path / "picked.py"), "All Files (*)")

    monkeypatch.setattr(QFileDialog, "getExistingDirectory", fake_existing_dir)
    monkeypatch.setattr(QFileDialog, "getOpenFileName", fake_open_file)

    worker_out: dict[str, object] = {}

    def worker():
        worker_out["folder"] = bridge.pick_folder(str(tmp_path))
        worker_out["files"] = bridge.pick_files(str(tmp_path), multiple=False)
        worker_out["popout"] = bridge.popout_window("diff", title="Diff")
        worker_out["popout_thread_ok"] = len(desktop_mod._WINDOWS) == 2

    t = threading.Thread(target=worker, daemon=True)
    desktop_mod._QT_LOOP_RUNNING = True
    t.start()
    try:
        assert _pump_until(app, lambda: not t.is_alive(), timeout_s=4.0)
        t.join(timeout=3.0)
        assert not t.is_alive()

        assert worker_out["folder"] == str(tmp_path)
        assert worker_out["files"] == [str(tmp_path / "picked.py")]
        assert worker_out["popout"]["ok"] is True
        assert worker_out["popout"]["native"] is True
        assert worker_out["popout_thread_ok"] is True

        main_thread = desktop_mod._QT_MAIN_THREAD
        assert recorded == [
            ("folder", main_thread, win),
            ("file", main_thread, win),
        ]
    finally:
        desktop_mod._close_all_windows_direct(list(desktop_mod._WINDOWS), quit_app=False)
        app.processEvents()
        _reset_desktop_globals()


def test_capabilities_endpoint_reflects_live_desktop_capabilities(monkeypatch):
    from pedacito.gui import routes

    handler = dict(
        (path, fn) for method, path, fn in routes.ROUTE_DEFS if method == "GET"
    )["/api/desktop/capabilities"]

    monkeypatch.setattr(gui_server, "DESKTOP_ACTIVE", True)
    monkeypatch.setattr(
        desktop_mod, "active_capabilities",
        lambda: {"desktop": True, "native_pickers": False,
                 "drag_drop_paths": True, "popouts": True},
    )
    code, body = handler({})
    assert code == 200
    assert body == {"desktop": True, "native_pickers": False,
                    "drag_drop_paths": True, "popouts": True}

    monkeypatch.setattr(gui_server, "DESKTOP_ACTIVE", False)
    code2, body2 = handler({})
    assert code2 == 200
    assert body2 == {"desktop": False, "native_pickers": False,
                     "drag_drop_paths": False, "popouts": False}


# --------------------------------------------------------------------------- #
# 6. Clean shutdown ordering on native window close (X)
# --------------------------------------------------------------------------- #

@requires_pyside6
def test_native_shell_close_runs_stop_job_mcp_lsp_bus_close_before_shutdown(monkeypatch):
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QMainWindow
    from pedacito import lsp, mcp

    _qt_app()
    _reset_desktop_globals()
    order: list[str] = []

    monkeypatch.setattr(gui_jobs, "stop_job", lambda: order.append("stop_job") or True)
    monkeypatch.setattr(mcp, "close_all", lambda: order.append("mcp_close_all"))
    monkeypatch.setattr(lsp, "close_all", lambda: order.append("lsp_close_all"))

    orig_bus_close = gui_core.STATE.bus.close

    def tracked_bus_close():
        order.append("bus_close")
        orig_bus_close()

    monkeypatch.setattr(gui_core.STATE.bus, "close", tracked_bus_close)

    class _TrackedServer:
        server_address = ("127.0.0.1", 0)

        def __init__(self):
            self._stop = threading.Event()

        def serve_forever(self):
            self._stop.wait(5.0)

        def shutdown(self):
            order.append("server_shutdown")
            self._stop.set()

        def server_close(self):
            order.append("server_close")

    orig_show = QMainWindow.show
    close_timers: list[QTimer] = []

    def show_then_close(self_win):
        orig_show(self_win)
        t = QTimer()
        t.setSingleShot(True)
        t.timeout.connect(self_win.close)
        t.start(80)
        close_timers.append(t)

    monkeypatch.setattr(QMainWindow, "show", show_then_close)

    srv = _TrackedServer()
    try:
        res = desktop_mod._run_native_shell(srv, "http://127.0.0.1:8765/")
        assert res == "started"

        for hook in ("stop_job", "mcp_close_all", "lsp_close_all", "bus_close"):
            assert hook in order
            assert order.index(hook) < order.index("server_shutdown")
        assert order.index("server_shutdown") < order.index("server_close")
    finally:
        for t in close_timers:
            t.stop()
        _reset_desktop_globals()


# --------------------------------------------------------------------------- #
# 7. W055: startup failure after serve_thread.start() -> 1 reachable backend
# --------------------------------------------------------------------------- #

@requires_pyside6
def test_w055_startup_failure_after_serve_thread_start_single_backend(monkeypatch):
    from PySide6.QtWebEngineWidgets import QWebEngineView

    _qt_app()
    _reset_desktop_globals()

    srv = LocalHTTPServer(("127.0.0.1", 0), gui_server._Handler)
    port = srv.server_address[1]

    def boom_set_url(self_view, _qurl):
        raise RuntimeError("navigation init failed after serve_thread.start")

    monkeypatch.setattr(QWebEngineView, "setUrl", boom_set_url)

    serve_threads_seen: list[int] = []
    orig_serve_forever = srv.serve_forever

    def counted_serve_forever():
        serve_threads_seen.append(threading.get_ident())
        return orig_serve_forever()

    monkeypatch.setattr(srv, "serve_forever", counted_serve_forever)

    monkeypatch.setattr(gui_server, "create_server", lambda port=0: srv)
    monkeypatch.setattr(gui_server, "install_tee", lambda: None)
    monkeypatch.setattr(gui_server, "uninstall_tee", lambda _orig: None)
    monkeypatch.setattr(gui_server, "install_runner", lambda: None)
    monkeypatch.setattr(gui_server, "uninstall_runner", lambda: None)
    monkeypatch.setattr(gui_server, "install_permission_broker", lambda: None)
    monkeypatch.setattr(gui_server, "uninstall_permission_broker", lambda: None)
    monkeypatch.setattr(gui_server.update_mod, "check_for_update_async", lambda **k: None)

    probe_out: dict[str, object] = {"status": 0, "body": b"", "desktop_threads": None, "err": None}

    def client_probe():
        try:
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                try:
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=1.0)
                    conn.request("GET", "/api/desktop/capabilities")
                    resp = conn.getresponse()
                    probe_out["status"] = resp.status
                    probe_out["body"] = resp.read()
                    conn.close()
                    if probe_out["status"] == 200 and len(serve_threads_seen) >= 2:
                        break
                except OSError:
                    pass
                time.sleep(0.05)
            probe_out["desktop_threads"] = [
                t for t in threading.enumerate()
                if t.name == "pedacito-desktop-server" and t.is_alive()
            ]
        except BaseException as exc:
            probe_out["err"] = exc
        finally:
            srv.shutdown()

    probe_thread = threading.Thread(target=client_probe, daemon=True)
    probe_thread.start()
    try:
        gui_server.run(port=0, open_browser=False, browser_only=False)
        probe_thread.join(timeout=5.0)
        assert probe_out["err"] is None
        assert probe_out["status"] == 200
        assert b'"desktop": false' in probe_out["body"]
        assert probe_out["desktop_threads"] == []
    finally:
        srv.shutdown()
        probe_thread.join(timeout=5.0)
        srv.server_close()
        _reset_desktop_globals()


# --------------------------------------------------------------------------- #
# 8. sessions.js non-blocking PDC.prompt / PDC.confirm migration
# --------------------------------------------------------------------------- #

def test_sessions_js_uses_non_blocking_pdc_dialogs():
    src = (ROOT / "pedacito" / "gui" / "static" / "views" / "sessions.js").read_text(
        encoding="utf-8"
    )
    assert "window.prompt" not in src
    assert "window.confirm" not in src
    assert "PDC.prompt(" in src
    assert "PDC.confirm(" in src

# --------------------------------------------------------------------------- #
# 9. Per-identity embedded browser profile (I01 browser-data namespace)
# --------------------------------------------------------------------------- #

@requires_pyside6
def test_identity_browser_profile_is_persistent_and_identity_scoped(
        tmp_path, monkeypatch):
    from pedacito import instances

    app = _qt_app()
    _reset_desktop_globals()
    root = tmp_path / "instances"
    instances.create_instance("work", instances_dir=root)
    monkeypatch.setenv(instances.ENV_INSTANCES_DIR, str(root))
    monkeypatch.setenv(instances.ENV_INSTANCE, "work")
    instances.reset_instance_identity()
    page = None
    profile = None
    try:
        identity = instances.freeze_instance(
            "work", env={instances.ENV_INSTANCES_DIR: str(root)})
        profile, browser_dir = desktop_mod._create_identity_browser_profile(app)
        assert browser_dir == identity.browser_data_dir
        assert browser_dir.is_dir()
        assert (browser_dir / "storage").is_dir()
        assert (browser_dir / "cache").is_dir()
        assert profile.isOffTheRecord() is False
        assert profile.persistentStoragePath() == str(browser_dir / "storage")
        assert profile.cachePath() == str(browser_dir / "cache")
        page_cls = desktop_mod._desktop_page_class(
            False, expected_port=8765, profile=profile)
        page = page_cls(None)
        assert page.profile() is profile
        assert profile.persistentStoragePath() == str(browser_dir / "storage")
    finally:
        if page is not None:
            from PySide6.QtCore import QCoreApplication, QEvent
            page.deleteLater()
            QCoreApplication.sendPostedEvents(
                None, QEvent.Type.DeferredDelete)
            app.processEvents()
            page = None
        if profile is not None:
            profile.deleteLater()
            app.processEvents()
        _reset_desktop_globals()
        instances.reset_instance_identity()
