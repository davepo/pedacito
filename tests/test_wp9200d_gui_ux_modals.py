"""WP-9200-D + WP-9201-D: Real-boundary regression tests for project-open
consistency, checkpoints diff pagination, SSE tab-switch reuse, mobile 375x812
layout, modal stack manager, discovery timeout/embed filter, first-run wizard
cleanup, DesktopBridge SIGABRT guard, and settings 409 revision conflicts.
"""
from __future__ import annotations

import json
import socket
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from pedacito import checkpoints as checkpoints_mod  # noqa: E402
from pedacito import config as config_mod  # noqa: E402
from pedacito import domcheck  # noqa: E402
from pedacito.gui import jobs as gui_jobs  # noqa: E402
from pedacito.gui import server as gui_server  # noqa: E402
from pedacito.gui import settings_api  # noqa: E402
from pedacito.local_server import LocalHTTPServer  # noqa: E402

# ruff: noqa: F811
from test_gui import gui as _shared_gui  # noqa: F401, E402

ROOT = Path(__file__).resolve().parents[1]
_HAS_PW = domcheck.available()[0]
requires_pw = pytest.mark.skipif(
    not _HAS_PW, reason="Playwright + Chromium not installed"
)


@pytest.fixture
def gui(_shared_gui):  # noqa: F401
    return _shared_gui


def _setup_config(gui) -> None:
    st, body = gui.post("/api/settings/setup", {
        "base_url": "http://127.0.0.1:1/v1",
        "model": "test-model",
        "vram_gb": "8",
    })
    assert st == 200 and body.get("ok") is True, body


def test_project_open_consistency_status_and_settings(gui, tmp_path):
    _setup_config(gui)
    proj = tmp_path / "opening_proj"
    proj.mkdir()
    with gui_server.STATE.lock:
        old_root, old_cfg = gui_server.STATE.root, gui_server.STATE.cfg
        gui_server.STATE.root = proj
        gui_server.STATE.cfg = None
    try:
        st_code, state_body = gui.get("/api/state")
        set_code, set_body = gui.get("/api/settings")
        assert st_code == 200
        assert set_code == 200
        assert state_body.get("project_opening") is True
        assert set_body.get("project_opening") is True
        assert state_body.get("profile_models") is not None
        assert len(state_body.get("profiles") or []) >= 0
        assert isinstance(set_body.get("calibration"), dict)
    finally:
        with gui_server.STATE.lock:
            gui_server.STATE.root = old_root
            gui_server.STATE.cfg = old_cfg


def test_checkpoints_root_diff_pagination_and_lazy_file(gui, tmp_path):
    _setup_config(gui)
    proj = tmp_path / "cp_large_repo"
    proj.mkdir()
    for i in range(60):
        (proj / f"file_{i:02d}.py").write_text(
            f"# file {i}\nVALUE = {i}\n", encoding="utf-8"
        )
    cp = checkpoints_mod.create_checkpoint(proj, "baseline", mode="manual")

    with gui_server.STATE.lock:
        old_root = gui_server.STATE.root
        gui_server.STATE.root = proj
    try:
        st, body = gui.get(
            f"/api/checkpoints/diff?id={cp['id']}&against=parent&summary=1&limit=20&offset=0"
        )
        assert st == 200 and body.get("ok") is True, body
        assert body.get("summary_only") is True
        assert body.get("truncated") is True
        assert body.get("total_files", 0) >= 60
        assert len(body.get("files") or []) == 20
        assert body.get("has_more") is True
        assert body.get("diff") == ""

        st_f, body_f = gui.get(
            f"/api/checkpoints/diff?id={cp['id']}&against=parent&file=file_00.py"
        )
        assert st_f == 200 and body_f.get("ok") is True, body_f
        assert "+# file 0" in (body_f.get("diff") or "")
        assert "file_01" not in (body_f.get("diff") or "")
    finally:
        with gui_server.STATE.lock:
            gui_server.STATE.root = old_root


def test_files_and_preview_cache_invalidation(gui, tmp_path):
    _setup_config(gui)
    proj = tmp_path / "preview_proj"
    proj.mkdir()
    (proj / "app.py").write_text("print('hi')\n", encoding="utf-8")

    with gui_server.STATE.lock:
        old_root = gui_server.STATE.root
        gui_server.STATE.root = proj
    try:
        st1, files1 = gui.get("/api/files")
        assert st1 == 200
        assert "index.html" not in (files1.get("files") or [])

        (proj / "index.html").write_text(
            "<!doctype html><h1>Hello</h1>", encoding="utf-8"
        )
        st2, files2 = gui.get("/api/files")
        st_p, prev = gui.get("/api/preview")
        assert st2 == 200 and "index.html" in (files2.get("files") or [])
        assert st_p == 200 and "index.html" in (prev.get("files") or [])
    finally:
        with gui_server.STATE.lock:
            gui_server.STATE.root = old_root


def test_settings_expected_revision_409_routes(gui):
    _setup_config(gui)
    _, payload = gui.get("/api/settings")
    rev = payload["user"]["revision"]
    assert rev

    for path, body in (
        ("/api/settings/set", {
            "file": "user", "changes": {"temperature": 0.2},
            "removes": [], "expected_revision": "stale-rev",
        }),
        ("/api/settings/profile", {
            "file": "user", "action": "create", "name": "p2",
            "values": {"model": "m2", "base_url": "http://127.0.0.1:1/v1"},
            "expected_revision": "stale-rev",
        }),
        ("/api/profiles/rename", {
            "file": "user", "old_name": "default", "new_name": "renamed",
            "expected_revision": "stale-rev",
        }),
        ("/api/settings/theme", {
            "gui_theme": "midnight", "expected_revision": "stale-rev",
        }),
    ):
        st, res = gui.post(path, body)
        assert st == 409, (path, st, res)
        assert res.get("stale") is True


def test_discovery_per_url_timeout_and_embed_filter(gui):
    _setup_config(gui)
    # 1. Hanging TCP socket that accepts and never writes
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(5)
    hang_port = sock.getsockname()[1]
    stop_hang = threading.Event()

    def _hang_accept():
        conns = []
        sock.settimeout(0.2)
        while not stop_hang.is_set():
            try:
                c, _ = sock.accept()
                conns.append(c)
            except TimeoutError:
                continue
            except OSError:
                break
        for c in conns:
            try:
                c.close()
            except OSError:
                pass

    t_hang = threading.Thread(target=_hang_accept, daemon=True)
    t_hang.start()

    # 2. Healthy mock OpenAI server
    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path.endswith("/models"):
                data = json.dumps({
                    "data": [
                        {"id": "mock-coder-7b"},
                        {"id": "nomic-embed-text"},
                        {"id": "embed-ignore-me"},
                    ]
                }).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            self.send_response(404)
            self.end_headers()

        def log_message(self, *args):
            return

    srv = LocalHTTPServer(("127.0.0.1", 0), _Handler)
    t_srv = threading.Thread(target=srv.serve_forever, daemon=True)
    t_srv.start()

    try:
        hang_url = f"http://127.0.0.1:{hang_port}/v1"
        healthy_url = f"http://127.0.0.1:{srv.server_port}/v1"
        res = settings_api.scan_models(urls=[hang_url, healthy_url], budget=6.0)
        ids = [m["model_id"] for m in (res.get("models") or [])]
        assert "mock-coder-7b" in ids

        probe = settings_api.probe_provider({
            "preset_id": "custom",
            "base_url": healthy_url,
            "api_key": "sk-test-000",
        })
        assert probe.get("ok") is True, probe
        probed_ids = [m["id"] for m in (probe.get("models") or [])]
        assert "mock-coder-7b" in probed_ids
        assert "nomic-embed-text" not in probed_ids
        assert "embed-ignore-me" not in probed_ids
    finally:
        stop_hang.set()
        srv.shutdown()
        srv.server_close()
        sock.close()


def test_first_run_wizard_clears_vram_error_and_registers_git_exclude(gui, tmp_path):
    repo = tmp_path / "git_wizard_repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)

    with gui_server.STATE.lock:
        old_root = gui_server.STATE.root
        gui_server.STATE.root = repo
        gui_server.STATE.error = "vram_gb is mandatory for local model servers"
        gui_server.STATE.add_message("system", "vram_gb is mandatory for local model servers", kind="error")
    try:
        st, body = gui.post("/api/settings/setup", {
            "base_url": "http://127.0.0.1:11434/v1",
            "model": "qwen3-8b",
            "vram_gb": "16",
        })
        assert st == 200 and body.get("ok") is True, body
        exclude_file = repo / ".git" / "info" / "exclude"
        assert exclude_file.is_file()
        assert ".pedacito/" in exclude_file.read_text(encoding="utf-8")
        assert "vram_gb" not in (gui_server.STATE.error or "").lower()
        assert not any(
            "vram_gb" in str(m.get("text") or "").lower()
            for m in gui_server.STATE.messages_snapshot()
        )
    finally:
        with gui_server.STATE.lock:
            gui_server.STATE.root = old_root


def test_desktop_bridge_without_qapplication_no_sigabrt():
    code = (
        "from pedacito.gui.desktop import DesktopBridge; "
        "b = DesktopBridge('http://127.0.0.1:9999'); "
        "caps = b.get_capabilities(); "
        "assert caps['desktop'] is False and caps['native_pickers'] is False and caps['popouts'] is False, caps; "
        "assert b.pick_folder() is None; "
        "assert b.pick_files() == []; "
        "print('OK')"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "OK" in proc.stdout


def test_default_thinking_alignment():
    cfg = config_mod.Config()
    cfg.model = "Qwen3.5-35B-A3B-GGUF"
    cfg.provider = "lemonade"
    cfg.base_url = "http://127.0.0.1:11434/v1"
    cfg.thinking_level = "default"
    cfg.allow_orchestrator_thinking_override = True
    gui_jobs._align_default_thinking(cfg, "Explain what main() does", route="ask")
    assert cfg.thinking_level != "default"
    assert cfg.thinking_level in ("off", "on", "low", "medium", "high", "xhigh")


@requires_pw
def test_playwright_mobile_375x812_sse_tabs_and_modal_stack(gui, tmp_path):
    _setup_config(gui)
    proj = tmp_path / "pw_proj"
    proj.mkdir()
    (proj / "README.md").write_text("# Demo\n", encoding="utf-8")

    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch()
        try:
            # 1. Mobile 375x812 portrait reachability
            page = browser.new_page(viewport={"width": 375, "height": 812})
            page.goto(f"http://127.0.0.1:{gui.port}/", wait_until="domcontentloaded")
            page.wait_for_selector("#sendBtn")
            page.wait_for_selector("#input")
            metrics = page.evaluate("""() => {
                const send = document.getElementById('sendBtn').getBoundingClientRect();
                const inp = document.getElementById('input').getBoundingClientRect();
                const tb = document.getElementById('topbar').getBoundingClientRect();
                return {
                    innerH: window.innerHeight,
                    innerW: window.innerWidth,
                    scrollW: document.documentElement.scrollWidth,
                    tbH: tb.height,
                    inpBottom: inp.bottom,
                    sendBottom: send.bottom,
                    sendRight: send.right,
                };
            }""")
            assert metrics["tbH"] < 120, metrics
            assert metrics["sendBottom"] <= 812, metrics
            assert metrics["inpBottom"] <= 812, metrics
            assert metrics["sendRight"] <= 375, metrics

            # 2. 8+ tab switches verifying SSE EventSource count <= 1
            page.set_viewport_size({"width": 1280, "height": 820})
            page.evaluate("""() => {
                window.__esInstances = [];
                const OrigES = window.EventSource;
                window.EventSource = function(url, cfg) {
                    const inst = new OrigES(url, cfg);
                    window.__esInstances.push(inst);
                    return inst;
                };
                window.EventSource.CONNECTING = OrigES.CONNECTING;
                window.EventSource.OPEN = OrigES.OPEN;
                window.EventSource.CLOSED = OrigES.CLOSED;
            }""")
            for _ in range(4):
                page.click("#newGuiSession")
                page.wait_for_timeout(120)
            tabs = page.locator(".sess-tab-main")
            count = tabs.count()
            assert count >= 3
            for i in range(8):
                tabs.nth(i % count).click()
                page.wait_for_timeout(80)
            open_es = page.evaluate(
                "() => (window.__esInstances || []).filter(e => e.readyState !== 2).length"
            )
            assert open_es <= 1, f"Leaked EventSources: {open_es}"

            # 3. Centralized Modal Stack Manager: stacked Escape, inert shell,
            #    click-through block, Tab focus trap, focus restore
            page.evaluate("""async () => {
                const { PDC } = await import('/static/app.js');
                window.__pdc = PDC;
            }""")
            page.focus("#settingsBtn")
            page.evaluate("""() => {
                const b1 = document.createElement('button');
                b1.id = 'm1Btn';
                b1.textContent = 'Modal1Action';
                window.__pdc.modal('Modal 1', b1, [{ label: 'Close' }]);
                const b2 = document.createElement('button');
                b2.id = 'm2Btn';
                b2.textContent = 'Modal2Action';
                window.__pdc.modal('Modal 2', b2, [{ label: 'Close' }]);
            }""")
            assert page.locator(".overlay").count() == 2
            assert page.evaluate("() => document.getElementById('shell').inert === true")
            # Escape closes ONLY topmost Modal 2
            page.keyboard.press("Escape")
            assert page.locator(".overlay").count() == 1
            assert page.locator("#m1Btn").count() == 1
            # Tab focus trap stays inside Modal 1
            for _ in range(5):
                page.keyboard.press("Tab")
                inside = page.evaluate(
                    "() => !!document.activeElement.closest('.modal')"
                )
                assert inside is True
            # Backdrop click on Modal 1 closes it and does NOT click #settingsBtn
            page.evaluate("() => { document.querySelector('.overlay').dispatchEvent(new MouseEvent('mousedown', { bubbles: true })); }")
            assert page.locator(".overlay").count() == 0
            assert page.evaluate("() => document.getElementById('shell').inert === false")
            assert page.evaluate("() => document.activeElement && document.activeElement.id") == "settingsBtn"
        finally:
            browser.close()
