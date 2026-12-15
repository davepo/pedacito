"""WP-9201-B2b real-boundary regressions: cooperative GUI Stop, cross-surface
W041 rate-limit pause/resume, and R1-NEW-03 GUI lookup-card error text.

Covers:
* no asynchronous PyThreadState_SetAsyncExc(..., KeyboardInterrupt) in GUI Stop;
  Stop is cooperative and never interrupts a mid-transaction write;
* real GUI in-place rate-limit pause via the installed hook, exact in-place
  resume after /api/rate-limit/auto-resume enables it (no top-level replay),
  no local auto-clear at reset_at, and Stop clearing #rateLimitCard immediately;
* TUI in-place auto-resume hook, honest auto-resume-off text, stale status
  clearing on Ctrl-C cancel;
* daemon successful resume clearing stale ws.error and /cancel settling an
  active or parked run as cancelled (never done with an empty error);
* GUI expandable tool cards rendering persisted observation text.
"""
from __future__ import annotations

import io
import json
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from pedacito import daemon  # noqa: E402
from pedacito import domcheck  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.gui import core, jobs  # noqa: E402
from pedacito.llm import LLMClient  # noqa: E402
from pedacito.llm.errors import RateLimitPausedError  # noqa: E402
from pedacito.tui import TuiSession  # noqa: E402
from tests.helpers.v092_harnesses import LoopbackMultiProviderServer  # noqa: E402

# ruff: noqa: F811
from test_gui import gui  # noqa: F401, E402

ROOT = Path(__file__).resolve().parents[1]
JOBS_PY = ROOT / "pedacito" / "gui" / "jobs.py"
CHAT_JS = ROOT / "pedacito" / "gui" / "static" / "views" / "chat.js"

requires_pw = pytest.mark.skipif(
    not domcheck.available()[0], reason="Playwright + Chromium not installed"
)


def _proxy(state):
    class _StateProxy:
        def _resolve(self):
            return state

        def __getattr__(self, name):
            return getattr(state, name)

    return _StateProxy()


def _wait_until(predicate, timeout=8.0, interval=0.02):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


# ---------------------------------------------------------------------------
# 1. Cooperative GUI Stop (no async KeyboardInterrupt injection)
# ---------------------------------------------------------------------------

def test_gui_jobs_never_injects_async_keyboardinterrupt():
    src = JOBS_PY.read_text(encoding="utf-8")
    assert "PyThreadState_SetAsyncExc" not in src
    assert "ctypes.pythonapi" not in src


def test_gui_stop_is_cooperative_and_never_interrupts_mid_write(
        tmp_path, monkeypatch):
    state = core.State(session_id="wp9201b2b-coop-stop",
                       load_global_threads=False)
    state.cfg = Config()
    state.save_active_thread = lambda **_k: None
    monkeypatch.setattr(jobs, "STATE", _proxy(state))
    monkeypatch.setattr(jobs, "_notify_job", lambda *_a: None)
    monkeypatch.setattr(jobs, "_push_hardware", lambda: None)

    interrupted: list[bool] = []
    mid_write = threading.Event()
    finished_transaction = threading.Event()

    def transactional_worker(job):
        try:
            (tmp_path / "a.txt").write_text("first\n", encoding="utf-8")
            mid_write.set()
            # Stop lands here; the write/checkpoint must finish untouched.
            time.sleep(0.25)
            (tmp_path / "b.txt").write_text("complete\n", encoding="utf-8")
            finished_transaction.set()
        except KeyboardInterrupt:
            interrupted.append(True)
            raise

    job = jobs.spawn("task", "multi-file edit", transactional_worker)
    assert job is not None
    assert mid_write.wait(5.0)
    assert jobs.stop_job() is True
    assert job.thread.join(timeout=5.0) or not job.thread.is_alive()
    assert finished_transaction.is_set()
    assert interrupted == []
    assert (tmp_path / "b.txt").read_text(encoding="utf-8") == "complete\n"
    assert job.terminal_status == "cancelled"
    # The cancelled worker settled cooperatively (no async exception needed).
    assert not job.active

    # A worker that actually honors cancel_event stops cleanly on Stop.
    observed_cancel = threading.Event()

    def cooperative_worker(job):
        while not job.cancel_event.wait(0.05):
            pass
        observed_cancel.set()

    job2 = jobs.spawn("task", "cooperative wait", cooperative_worker)
    assert job2 is not None
    assert jobs.stop_job() is True
    assert observed_cancel.wait(3.0)
    assert job2.thread.join(timeout=5.0) or not job2.thread.is_alive()
    assert job2.terminal_status == "cancelled"
    assert interrupted == []


# ---------------------------------------------------------------------------
# 2. GUI real in-place W041 pause/resume + /api/rate-limit/auto-resume + Stop
# ---------------------------------------------------------------------------

def _gui_rate_limit_cfg(provider: LoopbackMultiProviderServer) -> Config:
    cfg = Config()
    cfg.base_url = provider.openai_base_url
    cfg.model = "mock-model"
    cfg.provider = "openai"
    cfg.active_tier = "hosted"
    cfg.api_key = f"sk-wp9201b2b-gui-{time.time_ns()}"
    cfg.log_events = False
    cfg.log_sessions = False
    cfg.use_memory = False
    cfg.use_skills = False
    cfg.allow_mcp = False
    cfg.git_context = False
    cfg.auto_fit = False
    cfg.context_tokens = 8192
    cfg.reserve_tokens = 2048
    cfg.max_tokens_answer = 64
    return cfg


def _spawn_gui_chat_job():
    calls: list[int] = []

    def chat_worker(job):
        calls.append(1)
        p = jobs._project(need_index=False)
        with jobs.session(p, job, interactive=False, lock=False) as feed:
            answer = p.client.chat(
                [{"role": "user", "content": "Reply OK"}],
                max_tokens=32, stream=False)
            feed.finish(str(answer), kind="answer")

    job = jobs.spawn("task", "rate-limit chat", chat_worker)
    assert job is not None
    return job, calls


def _clear_first_run_setup(gui):
    st, body = gui.post("/api/settings/setup", {
        "base_url": "http://127.0.0.1:8080/v1",
        "model": "demo-model",
        "vram_gb": "8",
    })
    assert st == 200 and body["ok"], body


def _setup_loopback_gui_project(gui, tmp_path, provider):
    _clear_first_run_setup(gui)
    proj = tmp_path / "proj"
    proj.mkdir(parents=True, exist_ok=True)
    (proj / "app.py").write_text("print('hi')\n", encoding="utf-8")
    cfg = _gui_rate_limit_cfg(provider)
    with core.STATE.lock:
        core.STATE.root = proj
        core.STATE.cfg = cfg
        core.STATE.idx = None
        core.STATE.agent = None
        core.STATE.client = LLMClient(cfg)
    return proj, cfg


@requires_pw
def test_gui_real_rate_limit_pause_toggle_resume_and_stop_clears_card(
        gui, tmp_path):
    from playwright.sync_api import sync_playwright

    errors: list[str] = []
    with LoopbackMultiProviderServer() as provider:
        provider.enqueue({"status": 429, "retry_after": 400})
        provider.enqueue({"text": "OK"})
        _setup_loopback_gui_project(gui, tmp_path, provider)
        page_errors: list[str] = []
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 1400, "height": 900})
                page.on("pageerror", lambda err: page_errors.append(
                    f"pageerror: {err}"))
                page.on(
                    "console",
                    lambda msg: page_errors.append(f"console: {msg.text}")
                    if msg.type == "error" else None,
                )
                page.goto(f"http://127.0.0.1:{gui.port}/",
                          wait_until="domcontentloaded", timeout=15000)
                page.wait_for_selector("#sendBtn", state="visible",
                                       timeout=15000)
                page.wait_for_function(
                    "() => !!(window.PDC.S && window.PDC.S.statusLoaded)",
                    timeout=10000)

                job, calls = _spawn_gui_chat_job()
                assert _wait_until(lambda: provider.requests_for("openai"),
                                   timeout=15.0)
                assert _wait_until(
                    lambda: gui.get("/api/state")[1].get("rate_limit") is not None,
                    timeout=15.0)
                page.wait_for_selector("#rateLimitCard", state="visible",
                                       timeout=20000)
                st = gui.get("/api/state")[1]
                assert st["job"] and st["job"]["id"] == job.id
                rl = st["rate_limit"]
                assert rl and rl["auto_resume"] is False
                assert rl["provider"]
                # The pending call is parked in place, not replayed/finished.
                assert calls == [1]

                # Let reset_at pass while auto-resume is still off: the card
                # must NOT locally auto-clear (backend rate_limit still set).
                with core.STATE.lock:
                    core.STATE.rate_limit["reset_at"] = time.time() - 1.0
                page.wait_for_timeout(1400)
                assert page.locator("#rateLimitCard").count() == 1
                assert gui.get("/api/state")[1]["rate_limit"] is not None
                assert calls == [1]

                # Toggle auto-continue on through the real HTTP route/UI: the
                # parked hook wakes and resumes the SAME pending call.
                page.locator(
                    "#rateLimitCard input[type=checkbox]").click(timeout=5000)
                page.wait_for_selector("#rateLimitCard", state="detached",
                                       timeout=10000)
                assert _wait_until(
                    lambda: len(provider.requests_for("openai")) == 2,
                    timeout=8.0)
                assert _wait_until(
                    lambda: not gui.get("/api/state")[1]["job"], timeout=10.0)
                assert calls == [1]          # top-level job never replayed
                st = gui.get("/api/state")[1]
                assert st["rate_limit"] is None
                assert st["terminal_status"] == "success"
                page.wait_for_function(
                    "() => !(window.PDC.S.status && window.PDC.S.status.job)"
                    " && !window.PDC.S.rateLimit", timeout=5000)
                assert not page_errors, page_errors
            finally:
                browser.close()
    assert isinstance(errors, list)


@requires_pw
def test_gui_real_stop_clears_rate_limit_card_immediately(gui, tmp_path):
    from playwright.sync_api import sync_playwright

    with LoopbackMultiProviderServer() as provider:
        provider.enqueue({"status": 429, "retry_after": 400})
        _setup_loopback_gui_project(gui, tmp_path, provider)
        page_errors: list[str] = []
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 1400, "height": 900})
                page.on("pageerror", lambda err: page_errors.append(
                    f"pageerror: {err}"))
                page.goto(f"http://127.0.0.1:{gui.port}/",
                          wait_until="domcontentloaded", timeout=15000)
                page.wait_for_selector("#sendBtn", state="visible",
                                       timeout=15000)
                page.wait_for_function(
                    "() => !!(window.PDC.S && window.PDC.S.statusLoaded)",
                    timeout=10000)

                job, calls = _spawn_gui_chat_job()
                assert _wait_until(
                    lambda: gui.get("/api/state")[1]["rate_limit"] is not None,
                    timeout=8.0)
                page.wait_for_selector("#rateLimitCard", state="visible",
                                       timeout=10000)
                assert _wait_until(
                    lambda: page.locator("#sendBtn").inner_text().strip()
                    == "Stop", timeout=5000)
                req_before = len(provider.requests_for("openai"))
                page.click("#sendBtn")
                page.wait_for_selector("#rateLimitCard", state="detached",
                                       timeout=5000)
                assert _wait_until(
                    lambda: not gui.get("/api/state")[1]["job"], timeout=10.0)
                job.thread.join(timeout=5.0)
                assert calls == [1]
                assert len(provider.requests_for("openai")) == req_before
                st = gui.get("/api/state")[1]
                assert st["rate_limit"] is None
                assert job.terminal_status == "cancelled"
                assert not page_errors, page_errors
            finally:
                browser.close()


# ---------------------------------------------------------------------------
# 3. R1-NEW-03 GUI expandable tool cards render observation text
# ---------------------------------------------------------------------------

@requires_pw
def test_gui_tool_card_renders_persisted_error_preview(gui, tmp_path):
    from playwright.sync_api import sync_playwright

    _clear_first_run_setup(gui)
    proj = tmp_path / "proj"
    proj.mkdir()
    with core.STATE.lock:
        core.STATE.root = proj
        core.STATE.cfg = Config(model="demo-model")
    message = "ERROR: write needs permission approval for todo.py"
    core.STATE.add_message("user", "write todo.py")
    core.STATE.add_message(
        "assistant", "No edits applied.", kind="result",
        tool_timeline=[
            {
                "id": "step-1", "tool": "write",
                "args_preview": "todo.py", "output_preview": message,
                "status": "error", "ok": False, "chars": len(message),
                "duration_ms": 12, "exit_code": None, "started_at": 0,
            },
            {
                "id": "step-2", "tool": "read",
                "args_preview": "missing.py",
                "preview": "ERROR: persisted preview fallback text",
                "status": "error", "ok": False, "chars": 44,
                "duration_ms": 3, "exit_code": None, "started_at": 0,
            },
        ])
    page_errors: list[str] = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1200, "height": 800})
            page.on("pageerror", lambda err: page_errors.append(str(err)))
            page.goto(f"http://127.0.0.1:{gui.port}/",
                      wait_until="domcontentloaded", timeout=15000)
            page.wait_for_selector(".inline-tool-card", state="visible",
                                   timeout=15000)
            cards = page.locator(".inline-tool-card")
            assert cards.count() >= 2
            page.locator(".inline-tool-card summary").first.click()
            first_out = page.locator(".inline-tool-card .itc-out").first
            first_out.wait_for(state="visible", timeout=5000)
            assert message in first_out.inner_text()
            page.locator(".inline-tool-card summary").nth(1).click()
            second_out = page.locator(".inline-tool-card .itc-out").nth(1)
            second_out.wait_for(state="visible", timeout=5000)
            assert "persisted preview fallback text" in second_out.inner_text()
            assert not page_errors, page_errors
        finally:
            browser.close()


# ---------------------------------------------------------------------------
# 4. TUI W041 hook, honest auto-resume-off text, cancel status clear
# ---------------------------------------------------------------------------

def test_tui_auto_resume_on_installs_hook_and_resumes_in_place(tmp_path):
    session = TuiSession(tmp_path, Config(auto_resume_rate_limits=True),
                         headless=True, stdout=io.StringIO())
    try:
        session._install_run_runtime()
        hook = getattr(session.cfg, "_rate_limit_pause_hook", None)
        assert callable(hook)
        started = time.monotonic()
        assert hook("openai", "cred", time.time() + 0.15, 0.15, False) is True
        assert time.monotonic() - started >= 0.1
        assert any("rate limit reset; resuming" in line
                   for line in session.activity)
    finally:
        session.close()


def test_tui_auto_resume_off_is_honest_and_cancel_clears_status(tmp_path):
    session = TuiSession(tmp_path, Config(auto_resume_rate_limits=False),
                         headless=True, stdout=io.StringIO())
    try:
        session._install_run_runtime()
        assert not callable(getattr(
            session.cfg, "_rate_limit_pause_hook", None))
        reset_at = time.time() + 400.0
        session._on_event("rate_limit", {
            "provider": "openai", "retry_after_s": 400.0,
            "reset_at": reset_at, "remaining_s": 400.0})
        assert "resuming in" not in session._stream_status
        assert "paused" in session._stream_status
        assert "auto-resume is off" in session._stream_status
        notice = RateLimitPausedError(
            "cooldown", provider="openai", retry_after_s=400.0,
            reset_at=reset_at)
        session._show_rate_limit_pause(notice)
        joined = "\n".join(session.activity)
        assert "will continue once" not in joined
        assert "re-run" in joined

        # Ctrl-C cancels and clears stale rate-limit status; a late countdown
        # event must not overwrite the cancellation status.
        session._cancel_task()
        assert "rate limited" not in session._stream_status.lower()
        session._on_event("rate_limit", {
            "provider": "openai", "retry_after_s": 399.0,
            "reset_at": reset_at, "remaining_s": 399.0})
        assert "resuming in" not in session._stream_status
        assert "rate limited" not in session._stream_status.lower()
    finally:
        session.close()


# ---------------------------------------------------------------------------
# 5. Daemon W041 stale ws.error clear + cancel non-done state
# ---------------------------------------------------------------------------

def _daemon_request(info, method, path, body=None, *, token=None, timeout=4.0):
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if token is not None:
        headers["X-Pedacito-Token"] = token
    req = urllib.request.Request(
        str(info["url"]).rstrip("/") + path, data=data, headers=headers,
        method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as response:
            raw = response.read()
            status = int(getattr(response, "status", 200) or 200)
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        status = int(exc.code)
    payload = json.loads(raw.decode("utf-8")) if raw else {}
    return status, payload


def test_daemon_resume_clears_stale_pause_error_and_cancel_is_not_done(
        tmp_path):
    calls: list[int] = []

    def runner(ctx, task, apply_):
        calls.append(1)
        hook = getattr(ctx.cfg, "_rate_limit_pause_hook", None)
        assert callable(hook)
        assert hook("openai", "cred-A", time.time() + 30.0, 30.0, False) is True
        return {"reply": "resumed ok",
                "tokens": {"prompt": 2, "completion": 1, "total": 3}}

    srv = daemon.DaemonServer(
        state_dir=tmp_path / "state",
        cfg=Config(auto_resume_rate_limits=True), runner=runner)
    info = srv.start()
    try:
        root = tmp_path / "proj"
        root.mkdir()
        code, created = _daemon_request(
            info, "POST", "/v1/sessions",
            {"root": str(root), "background": True}, token=info["token"])
        assert code == 201, created
        sid = created["session_id"]
        ws = srv.get_session(sid)
        code, body = _daemon_request(
            info, "POST", f"/v1/sessions/{sid}/prompt",
            {"task": "resume me"}, token=info["token"])
        assert code == 202, body
        assert _wait_until(lambda: ws.state == "paused_rate_limit",
                           timeout=6.0)
        assert "Rate limit" in ws.error
        with srv._lock:
            ws.rate_limit_reset_at = time.time() - 0.1
        assert _wait_until(
            lambda: ws.state == "done" and not ws.workers, timeout=8.0)
        assert calls == [1]                  # in-place resume, no replay
        assert ws.error == ""                # stale pause error cleared
        assert ws.metadata()["error"] == ""
        assert ws.tokens["total"] == 3
    finally:
        srv.stop()

    # Parked cooldown canceled via the real HTTP /cancel endpoint.
    def parked_runner(ctx, task, apply_):
        hook = getattr(ctx.cfg, "_rate_limit_pause_hook", None)
        assert callable(hook)
        return {"reply": str(
            hook("openai", "cred-B", time.time() + 300.0, 300.0, False))}

    srv2 = daemon.DaemonServer(
        state_dir=tmp_path / "state2",
        cfg=Config(auto_resume_rate_limits=True), runner=parked_runner)
    info2 = srv2.start()
    try:
        root2 = tmp_path / "proj2"
        root2.mkdir()
        code, created2 = _daemon_request(
            info2, "POST", "/v1/sessions",
            {"root": str(root2), "background": True}, token=info2["token"])
        assert code == 201, created2
        sid2 = created2["session_id"]
        ws2 = srv2.get_session(sid2)
        code, body = _daemon_request(
            info2, "POST", f"/v1/sessions/{sid2}/prompt",
            {"task": "park then cancel"}, token=info2["token"])
        assert code == 202, body
        assert _wait_until(lambda: ws2.state == "paused_rate_limit",
                           timeout=6.0)
        code, cancelled = _daemon_request(
            info2, "POST", f"/v1/sessions/{sid2}/cancel", {},
            token=info2["token"])
        assert code == 200 and cancelled["cancelled"] is True
        assert _wait_until(lambda: not ws2.workers, timeout=6.0)
        assert ws2.state != "done"
        assert ws2.state in ("cancelled", "idle")
        assert "cancel" in str(ws2.error).lower()

        # Cancel of an active run that returns a normal result is not `done`.
        started = threading.Event()

        def active_runner(ctx, task, apply_):
            started.set()
            while not ctx.cancel_event.is_set():
                ctx.cancel_event.wait(0.02)
            return {"reply": "finished after cancel"}

        srv2._runner = active_runner
        code, created3 = _daemon_request(
            info2, "POST", "/v1/sessions",
            {"root": str(root2), "background": True}, token=info2["token"])
        assert code == 201, created3
        sid3 = created3["session_id"]
        ws3 = srv2.get_session(sid3)
        code, body = _daemon_request(
            info2, "POST", f"/v1/sessions/{sid3}/prompt",
            {"task": "active cancel"}, token=info2["token"])
        assert code == 202, body
        assert started.wait(3.0)
        code, cancelled = _daemon_request(
            info2, "POST", f"/v1/sessions/{sid3}/cancel", {},
            token=info2["token"])
        assert code == 200 and cancelled["cancelled"] is True
        assert _wait_until(lambda: not ws3.workers, timeout=6.0)
        assert ws3.state != "done"
        assert ws3.state in ("cancelled", "idle")
        assert "cancel" in str(ws3.error).lower()
    finally:
        srv2.stop()
