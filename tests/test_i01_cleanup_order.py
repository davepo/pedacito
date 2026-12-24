"""Regression test: temporary-instance GUI cleanup with real QtWebEngine.

The embedded desktop profile lives under the active identity's
``browser_data_dir``.  When a temporary instance context exits, its root must
stay deleted: tearing down only the Qt window/event loop is not enough if the
QWebEngineProfile survives until process exit and Chromium then flushes profile
files back into ``cache/browser`` after rmtree.
"""
from __future__ import annotations

import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from pedacito.gui import desktop

ROOT = Path(__file__).resolve().parents[1]
_HAS_PYSIDE6 = desktop.desktop_available()[0]

_SCRIPT = textwrap.dedent(
    """
    import http.server
    import os
    import sys
    import threading
    import time
    from pathlib import Path

    from pedacito import instances
    from pedacito.gui import desktop

    base = Path(sys.argv[1])
    root = base / "instances"
    os.environ[instances.ENV_INSTANCES_DIR] = str(root)

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = (
                b"<!doctype html><html><body><h1>cleanup probe</h1>"
                b"<script>"
                b'localStorage.setItem("k", "v");'
                b'setInterval(()=>localStorage.setItem("k", String(Date.now())), 20);'
                b"</script></body></html>"
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    web = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=web.serve_forever, daemon=True).start()
    port = web.server_address[1]

    class Server:
        server_address = ("127.0.0.1", port)

        def __init__(self):
            self._stop = threading.Event()

        def serve_forever(self):
            self._stop.wait(5.0)

        def shutdown(self):
            self._stop.set()

        def server_close(self):
            pass

    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QMainWindow, QApplication

    app = desktop._ensure_qapplication()
    orig_show = QMainWindow.show

    def show_then_close(self):
        orig_show(self)
        timer = QTimer(self)
        timer.setSingleShot(True)
        timer.timeout.connect(self.close)
        timer.start(600)
        self._pedacito_close_timer = timer

    QMainWindow.show = show_then_close

    def descendants(pid):
        out = []
        try:
            raw = Path(f"/proc/{pid}/task/{pid}/children").read_text().split()
        except OSError:
            return out
        for child in raw:
            try:
                child_pid = int(child)
            except ValueError:
                continue
            out.append(child_pid)
            out.extend(descendants(child_pid))
        return out

    with instances.temporary_instance(
            "tmp-i01-cleanup", instances_dir=root) as identity:
        instances.freeze_instance(
            identity.name, instances_dir=root,
            env={instances.ENV_INSTANCES_DIR: str(root)})
        result = desktop._run_native_shell(
            Server(), f"http://127.0.0.1:{port}/")
        assert result == "started", result
        assert identity.browser_data_dir.is_dir()
        deadline = time.monotonic() + 1.0
        alive = []
        while True:
            alive = []
            for pid in descendants(os.getpid()):
                try:
                    cmd = Path(f"/proc/{pid}/cmdline").read_bytes().replace(
                        b"\\0", b" ").decode("utf-8", "replace")
                except OSError:
                    continue
                if "QtWebEngineProcess" in cmd and "--type=zygote" not in cmd:
                    alive.append((pid, cmd))
            if not alive or time.monotonic() >= deadline:
                break
            time.sleep(0.02)
        assert not alive, alive
        assert any(identity.browser_data_dir.rglob("*"))
    assert not identity.root.exists(), list(identity.root.rglob("*"))
    web.shutdown()
    web.server_close()
    print("cleanup-ok")
    """
)


@pytest.mark.skipif(not _HAS_PYSIDE6,
                    reason="PySide6 desktop extra is not installed")
def test_temporary_instance_gui_teardown_leaves_no_browser_profile(tmp_path):
    script = tmp_path / "probe.py"
    script.write_text(_SCRIPT, encoding="utf-8")
    env = dict(os.environ)
    env.update({
        "HOME": str(tmp_path / "home"),
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
        "XDG_STATE_HOME": str(tmp_path / "state"),
        "XDG_CACHE_HOME": str(tmp_path / "cachehome"),
        "XDG_DATA_HOME": str(tmp_path / "data"),
        "QTWEBENGINE_DISABLE_SANDBOX": "1",
    })
    if sys.platform.startswith("linux") and not (
            env.get("DISPLAY") or env.get("WAYLAND_DISPLAY")):
        env["QT_QPA_PLATFORM"] = "offscreen"
    existing_pythonpath = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = (
        str(ROOT) if not existing_pythonpath
        else str(ROOT) + os.pathsep + existing_pythonpath)

    proc = subprocess.Popen(
        [sys.executable, str(script), str(tmp_path)],
        cwd=str(ROOT), env=env, text=True,
        encoding="utf-8", errors="replace",
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        start_new_session=(os.name != "nt"))
    try:
        stdout, stderr = proc.communicate(timeout=30)
    except subprocess.TimeoutExpired:
        proc.kill()
        stdout, stderr = proc.communicate()
        pytest.fail(f"desktop teardown probe timed out\n{stdout}\n{stderr}")
    assert proc.returncode == 0, (stdout, stderr)
    assert "cleanup-ok" in stdout

    instance_root = tmp_path / "instances" / "tmp-i01-cleanup"
    deadline = time.monotonic() + 1.5
    while time.monotonic() < deadline:
        assert not instance_root.exists(), list(instance_root.rglob("*"))
        time.sleep(0.05)
    if os.name != "nt":
        pgid = proc.pid
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            try:
                os.killpg(pgid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        else:
            pytest.fail("QtWebEngine child process group remained after exit")
