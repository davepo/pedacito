"""WP-9202-B real-boundary tests: remote PWA rate limit + CSRF rehydration,
post-upgrade GUI restart launch-surface preservation and spawn/exec honesty,
plus app.js modularization/module-contract checks.

Exercises the real HTTP remote handler/routes, real CLI argparse parser, real
permission broker, real sockets and real Chromium (when Playwright exists).
"""
from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_gui import Client, gui as _shared_gui  # noqa: E402,F401

from pedacito import domcheck  # noqa: E402
from pedacito import remote_server as rs  # noqa: E402
from pedacito.cli.parser import build_parser  # noqa: E402
from pedacito.gui import core as gui_core  # noqa: E402
from pedacito.gui import server as gui_server  # noqa: E402
from pedacito.gui.routes import jobs as gui_jobs  # noqa: E402
from pedacito.local_server import LocalHTTPServer  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "pedacito" / "gui" / "static"
_HAS_PW = domcheck.available()[0]
requires_pw = pytest.mark.skipif(
    not _HAS_PW, reason="Playwright + Chromium not installed")


@pytest.fixture
def gui(_shared_gui):  # noqa: F811
    return _shared_gui


class _NamedOs:
    """Per-module os proxy that reports a chosen os.name without mutating the
    real os module (changing os.name globally breaks pathlib on Windows)."""

    def __init__(self, name: str) -> None:
        self.name = name

    def __getattr__(self, attr: str):
        return getattr(os, attr)


def _patch_os_name(monkeypatch, module, name: str) -> None:
    proxy = _NamedOs(name)
    monkeypatch.setattr(module, "os", proxy)
    # bind_routes() rebinds route functions into the GUI server module, so
    # their __globals__ is the server namespace rather than the route module.
    fn = getattr(module, "_restart_process", None)
    globs = getattr(fn, "__globals__", None)
    if isinstance(globs, dict) and globs.get("os") is not proxy:
        monkeypatch.setitem(globs, "os", proxy)


@pytest.fixture
def remote_server(tmp_path, monkeypatch):
    import pedacito.config as config_mod

    monkeypatch.setattr(config_mod, "USER_CONFIG",
                        tmp_path / "cfg" / "config.toml")
    manager = rs.RemoteManager(token_ttl_s=3600, read_only=False)
    rs.install_routes(manager)
    handler = rs.RemoteHandler.make(manager)
    srv = LocalHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    client = Client(srv.server_address[1])
    client.manager = manager
    try:
        yield client, manager, srv.server_address[1]
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(5)


def _pair(client, manager):
    code = manager.pairing.issue_code()
    status, headers, payload = client.req(
        "POST", "/api/remote/pair", {"code": code})
    assert status == 200, payload
    return json.loads(payload), headers


def _sw_shell_paths() -> list[str]:
    sw = (STATIC / "sw.js").read_text(encoding="utf-8")
    m = re.search(r"const SHELL = \[(.*?)\];", sw, flags=re.S)
    assert m
    return re.findall(r"'([^']+)'", m.group(1))


# ---------------------------------------------------------------------------
# (a) static shell / SW precache burst never trips the 120/min API limiter
# ---------------------------------------------------------------------------

def test_remote_static_shell_burst_zero_429_but_api_limiter_still_enforced(
        remote_server):
    client, manager, _port = remote_server
    shell = _sw_shell_paths()
    assert len(shell) >= 60
    # 2 full precache passes + extras = 150+ public shell / SW requests.
    burst = shell + shell + ["/sw.js", "/manifest.webmanifest"] * 10
    assert len(burst) >= 150
    statuses = [client.req("GET", path)[0] for path in burst]
    assert 429 not in statuses, statuses.count(429)
    assert set(statuses) == {200}, sorted(set(statuses))

    # Static traffic must not have consumed the API bucket.
    issued, _headers = _pair(client, manager)
    hdr = {"Authorization": "Bearer " + issued["token"]}
    api_statuses = []
    for _ in range(rs.API_RATE_CAPACITY + 5):
        st, _h, _b = client.req("GET", "/api/remote/status", headers=hdr)
        api_statuses.append(st)
    assert api_statuses[:rs.API_RATE_CAPACITY].count(200) == rs.API_RATE_CAPACITY
    # On slow Windows CI runners, sending 125 HTTP requests can span >0.5s and
    # refill 1 token mid-burst; at least 3 of the 5 excess requests must 429.
    assert api_statuses.count(429) >= 3 and api_statuses[-1] == 429, api_statuses[-10:]


# ---------------------------------------------------------------------------
# (b) reload loses JS memory -> cookie-backed status rehydrates CSRF -> 200
# ---------------------------------------------------------------------------

def test_remote_reload_cookie_rehydrates_csrf_and_permission_post_200(
        remote_server, tmp_path, monkeypatch):
    client, manager, _port = remote_server
    issued, headers = _pair(client, manager)
    cookie = next((v for k, v in headers.items()
                   if k.lower() == "set-cookie"), "")
    assert cookie.startswith(f"{rs.PAIRING_COOKIE_NAME}=")
    cookie_pair = cookie.split(";", 1)[0]

    # Simulate a page reload: JS token/CSRF memory is gone, only the HttpOnly
    # pairing cookie survives. GET /api/remote/status (app.js boot/reconnect)
    # rehydrates the CSRF bound to that cookie session.
    st, _h, raw = client.req("GET", "/api/remote/status",
                             headers={"Cookie": cookie_pair})
    assert st == 200, raw
    status_payload = json.loads(raw)
    assert status_payload["authenticated"] is True
    assert status_payload["csrf"] == issued["csrf"]

    # Park a real permission waiter in the GUI broker.
    result: dict = {}

    def worker():
        ok, detail = gui_core.STATE.request_permission({
            "category": "shell",
            "action_summary": "Run command: `echo ok`",
            "detail": "echo ok",
            "key": "echo ok",
        })
        result.update(ok=ok, detail=detail)

    t = threading.Thread(target=worker, daemon=True)
    t.start()
    deadline = time.monotonic() + 5.0
    pending = None
    while time.monotonic() < deadline:
        pending = gui_core.STATE.pending_permission
        if pending:
            break
        time.sleep(0.02)
    assert pending and pending.get("id"), "permission request never parked"
    pid = pending["id"]
    try:
        # POST with Cookie + rehydrated CSRF and NO Authorization header.
        st, _h, raw = client.req(
            "POST", "/api/remote/permission",
            {"id": pid, "decision": "allow_once"},
            headers={"Cookie": cookie_pair,
                     "X-Pedacito-CSRF": status_payload["csrf"]})
        assert st == 200, (st, raw)
        body = json.loads(raw)
        assert body["ok"] is True and body["decided"] == "allow_once"
        t.join(timeout=5)
        assert not t.is_alive()
        assert result.get("ok") is True
    finally:
        if t.is_alive():
            gui_core.STATE.decide_permission(pid, "deny")


@requires_pw
def test_real_browser_reload_rehydrates_remote_csrf(remote_server):
    from playwright.sync_api import sync_playwright

    client, manager, port = remote_server
    code = manager.pairing.issue_code()
    url = f"http://127.0.0.1:{port}/"
    result: dict = {}

    def worker():
        ok, detail = gui_core.STATE.request_permission({
            "category": "shell",
            "action_summary": "Run command: `echo browser`",
            "detail": "echo browser",
            "key": "echo browser",
        })
        result.update(ok=ok, detail=detail)

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            page.goto(url + "?pair=" + code, wait_until="domcontentloaded",
                      timeout=15000)
            page.wait_for_function(
                "() => window.PDC && PDC.remote && PDC.remote.csrf",
                timeout=15000)
            # Reload: PDC.remote starts null again; app boot rehydrates it
            # from the HttpOnly cookie via /api/remote/status.
            page.reload(wait_until="domcontentloaded", timeout=15000)
            page.wait_for_function(
                "() => window.PDC && PDC.remote && PDC.remote.csrf",
                timeout=15000)
            rehydrated = page.evaluate("() => PDC.remote")
            assert isinstance(rehydrated.get("csrf"), str) and len(rehydrated["csrf"]) == 64
            assert rehydrated.get("token", "") == ""
            t = threading.Thread(target=worker, daemon=True)
            t.start()
            deadline = time.monotonic() + 5.0
            pending = None
            while time.monotonic() < deadline:
                pending = gui_core.STATE.pending_permission
                if pending:
                    break
                time.sleep(0.02)
            assert pending and pending.get("id")
            try:
                res = page.evaluate(
                    """async (pid) => {
                        const j = await PDC.api('/api/remote/permission',
                            { id: pid, decision: 'allow_once' });
                        return { ok: j.ok, decided: j.decided, status: j._status };
                    }""",
                    pending["id"])
                assert res["status"] == 200 and res["ok"] is True, res
                t.join(timeout=5)
                assert result.get("ok") is True
            finally:
                if t.is_alive():
                    gui_core.STATE.decide_permission(pending["id"], "deny")
        finally:
            browser.close()


# ---------------------------------------------------------------------------
# (c) post-upgrade GUI restart: real parser + Windows/POSIX failure honesty
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("browser_only", [True, False])
def test_restart_argv_parses_with_real_cli_parser(monkeypatch, browser_only):
    parser = build_parser(lang="en")
    monkeypatch.setattr(gui_server, "_RUN_ARGS", SimpleNamespace(
        port=8765, open_browser=False, project="/tmp/pedacito-proj",
        profile="work", browser_only=browser_only))
    argv = gui_jobs._restart_argv()
    assert argv[:4] == [sys.executable, "-m", "pedacito", "gui"]
    ns = parser.parse_args(argv[3:])
    assert ns.cmd == "gui"
    assert ns.port == 8765
    assert ns.open_browser is False
    assert ns.browser_only is browser_only
    assert ns.profile == "work"
    assert ns.project == "/tmp/pedacito-proj"
    if browser_only:
        idx = argv.index("--browser")
        assert argv[idx + 1] == "--profile"
    else:
        assert "--browser" not in argv
    assert not any("chromium" in part for part in argv)


def test_windows_popen_failure_keeps_real_gui_socket_serving(gui, monkeypatch):
    with gui_core.STATE.lock:
        prev_run = dict(gui_core.STATE.update_run)
        prev_job = gui_core.STATE.job
        gui_core.STATE.update_run = {
            "running": False, "ok": True, "code": 0, "output": "",
            "command": [], "detail": "", "cancelling": False,
        }
        gui_core.STATE.job = None
    _patch_os_name(monkeypatch, gui_jobs, "nt")
    monkeypatch.setattr(gui_jobs.time, "sleep", lambda _s: None)
    closed = {"called": False}

    def fail_popen(*_a, **_kw):
        raise OSError("blocked by policy")

    def fake_close():
        closed["called"] = True

    monkeypatch.setitem(gui_jobs._restart_process.__globals__,
                        "_close_for_restart", fake_close)
    monkeypatch.setattr(gui_jobs.subprocess, "Popen", fail_popen)
    try:
        status, body = gui.post("/api/update/restart", {})
        assert status == 500 and body["ok"] is False, (status, body)
        assert "Could not start the restarted Pedacito" in body["detail"]
        assert "blocked by policy" in body["detail"]
        assert closed["called"] is False
        # The real listening socket / handler is still serving.
        st, _h, _body = gui.req("GET", "/api/desktop/capabilities")
        assert st == 200
    finally:
        with gui_core.STATE.lock:
            gui_core.STATE.update_run = prev_run
            gui_core.STATE.job = prev_job


def test_posix_bad_executable_reports_honest_error_and_route_500(
        gui, monkeypatch):
    closed = []
    _patch_os_name(monkeypatch, gui_jobs, "posix")
    monkeypatch.setattr(gui_jobs.time, "sleep", lambda _s: None)
    monkeypatch.setitem(gui_jobs._restart_process.__globals__,
                        "_close_for_restart", lambda: closed.append(True))
    ready = threading.Event()
    outcome: dict = {}
    bad = ["/nonexistent/pedacito-upgraded", "gui", "--port", "8765"]
    res = gui_jobs._restart_process(bad, ready=ready, outcome=outcome)
    assert ready.is_set()
    assert res["ok"] is False
    assert "executable not found" in res["detail"]
    assert closed == []

    with gui_core.STATE.lock:
        prev_run = dict(gui_core.STATE.update_run)
        prev_job = gui_core.STATE.job
        gui_core.STATE.update_run = {
            "running": False, "ok": True, "code": 0, "output": "",
            "command": [], "detail": "", "cancelling": False,
        }
        gui_core.STATE.job = None
    monkeypatch.setattr(gui_server, "_restart_argv", lambda: list(bad))
    try:
        status, body = gui.post("/api/update/restart", {})
        assert status == 500 and body["ok"] is False, (status, body)
        assert "executable not found" in body["detail"]
        assert closed == []
        st, _state = gui.get("/api/state")
        assert st == 200
    finally:
        with gui_core.STATE.lock:
            gui_core.STATE.update_run = prev_run
            gui_core.STATE.job = prev_job


def test_posix_execv_oserror_is_reported_honestly(monkeypatch):
    _patch_os_name(monkeypatch, gui_jobs, "posix")
    monkeypatch.setattr(gui_jobs.time, "sleep", lambda _s: None)
    monkeypatch.setattr(gui_server, "_SERVER", None)
    monkeypatch.setattr(gui_server, "shutdown_server", lambda: None)
    monkeypatch.setitem(gui_jobs._restart_process.__globals__,
                        "_close_for_restart", lambda: None)

    def bad_execv(*_a):
        raise OSError("Exec format error")

    monkeypatch.setattr(gui_jobs.os, "execv", bad_execv)
    res = gui_jobs._restart_process([sys.executable, "-m", "pedacito", "gui"])
    assert res["ok"] is False
    assert "Exec format error" in res["detail"]


def test_app_js_modularization_loc_targets_and_dialogs_exports():
    app = (STATIC / "app.js").read_text(encoding="utf-8")
    dialogs = (STATIC / "views" / "dialogs.js").read_text(encoding="utf-8")
    assert len(app.splitlines()) < 3400
    assert len(dialogs.splitlines()) > 600
    assert "function imageGenDialog()" in app
    assert "createSkillsBrowser" in dialogs
    assert "initRemote" in dialogs and "rehydrateRemote" in dialogs
    assert "PDC.remote" in app
    assert "sanitizeDesktopBody" in app
    # sw.js keeps the real versioned shell list and resilient installation.
    sw = (STATIC / "sw.js").read_text(encoding="utf-8")
    assert "pedacito-shell-" in sw and "SHELL.includes(url.pathname)" in sw
