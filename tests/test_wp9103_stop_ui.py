"""WP-9103 (Task 3B): Stop / Force Stop UI reachability, honest non-LLM job labels,
and honest terminal-status / non-sensitive notifications (W089, W020).
"""
from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from pedacito import domcheck  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.gui import core, jobs  # noqa: E402

# ruff: noqa: F811
from test_gui import gui  # noqa: F401, E402

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "pedacito" / "gui" / "static"
WORKSPACE_JS = STATIC / "views" / "workspace.js"
PLAN_JS = STATIC / "views" / "plan.js"
CHAT_JS = STATIC / "views" / "chat.js"
APP_JS = STATIC / "app.js"

_HAS_PW = domcheck.available()[0]
requires_pw = pytest.mark.skipif(
    not _HAS_PW, reason="Playwright + Chromium not installed"
)


def _setup_project(gui, tmp_path: Path) -> Path:
    st, body = gui.post("/api/settings/setup", {
        "base_url": "http://127.0.0.1:8080/v1",
        "model": "demo-model",
        "vram_gb": "8",
    })
    assert st == 200 and body["ok"], body
    proj = tmp_path / "proj"
    proj.mkdir(parents=True, exist_ok=True)
    (proj / "app.py").write_text("print('hi')\n", encoding="utf-8")
    with core.STATE.lock:
        core.STATE.root = proj
        core.STATE.cfg = Config(model="demo-model")
    return proj


def _open_page(browser, base: str, errors: list[str]):
    page = browser.new_page(viewport={"width": 1400, "height": 900})
    page.on("pageerror", lambda err: errors.append(f"pageerror: {err}"))
    page.on(
        "console",
        lambda msg: errors.append(f"console: {msg.text}")
        if msg.type == "error"
        else None,
    )
    page.goto(base, wait_until="domcontentloaded", timeout=15000)
    page.wait_for_selector("#sendBtn", state="visible", timeout=15000)
    return page


def _spawn_stuck_job(kind: str = "task", title: str = "Long running task") -> tuple[core.Job, threading.Event]:
    """Spawn a real GUI job that resists cooperative cancel until `release.set()`."""
    release = threading.Event()
    started = threading.Event()

    def _worker(_job: core.Job):
        started.set()
        while not release.is_set():
            try:
                release.wait(0.1)
            except KeyboardInterrupt:
                # Simulate a worker wedged in C/socket cleanup ignoring the first interrupt.
                continue

    job = jobs.spawn(kind, title, _worker)
    assert job is not None
    assert started.wait(5.0)
    return job, release


# --------------------------------------------------------------------------- #
# Static ES-module contracts                                                  #
# --------------------------------------------------------------------------- #

def test_stop_ui_static_contracts():
    ws = WORKSPACE_JS.read_text(encoding="utf-8")
    pl = PLAN_JS.read_text(encoding="utf-8")
    ch = CHAT_JS.read_text(encoding="utf-8")
    app = APP_JS.read_text(encoding="utf-8")

    for name, src in (("workspace.js", ws), ("plan.js", pl), ("chat.js", ch)):
        assert "window.PDC" not in src, name
        assert ".innerHTML" not in src, name

    # stop(force) stamps cancelled_at locally and sends { force: true } when ready
    assert "j.cancelled_at = nowSec" in ws or "j.cancelled_at = Date.now() / 1000" in ws
    assert "force: true" in ws
    assert "isForceStopReady" in ws
    assert "useForceStopReady" in ws
    assert "stopButtonLabel" in ws

    # All UI surfaces keep Stop -> Force stop reachable (never hidden or permanently disabled)
    assert "liveStopBtn" in ws
    assert "activityStopBtn" in pl
    assert "planStopBtn" in pl
    assert "disabled=${!!j.cancelled}" not in pl
    assert "stopped ? null :" not in ws
    assert "stop(forceStopReady)" in ch
    assert "stop(forceReady)" in app

    # Non-LLM phase labels + EN/ES parity
    for kind in ("project", "index", "check", "calibrate", "benchmark"):
        assert f"'{kind}'" in ws
    assert "Opening project & refreshing index..." in ws
    assert "Building structural index..." in ws
    assert "Checking model server..." in ws
    assert "PDC.lang === 'es'" in ws

    # W089 + W020 in app.js & plan.js
    assert "resolveTerminalStatus" in app
    assert "resolveTerminalStatus" in pl
    assert "terminal_status" in app
    assert "last_job_done" in app
    assert "sanitizeDesktopBody" in app
    assert "PDC.lang === 'es'" in app
    assert "planTermBadge" in pl
    # Ensure RT.lastEndedJob is NOT wiped in applyStatus before components render
    assert_block_start = app.index("const justEnded = !j && (")
    assert_block_end = app.index("if (document.hidden)", assert_block_start)
    assert "RT.lastEndedJob = null" not in app[assert_block_start:assert_block_end]

    # W022 in plan.js
    assert "/api/plan" in pl
    assert "expected_version" in pl
    assert "planConflictBanner" in pl
    assert "planCompareBtn" in pl
    assert "planReloadDiskBtn" in pl
    assert "planOverwriteBtn" in pl
    assert "PDC.lang === 'es'" in pl


# --------------------------------------------------------------------------- #
# Playwright: Pointer Stop -> Stopping... -> Force stop across all surfaces   #
# --------------------------------------------------------------------------- #

@requires_pw
def test_playwright_pointer_stop_and_force_stop_across_all_surfaces(gui, tmp_path):
    from playwright.sync_api import sync_playwright

    _setup_project(gui, tmp_path)
    job, release = _spawn_stuck_job("task", "Refactoring module")
    stop_payloads: list[dict] = []
    errors: list[str] = []
    base = f"http://127.0.0.1:{gui.port}/"

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = _open_page(browser, base, errors)

                def _capture_stop(route):
                    raw = route.request.post_data or "{}"
                    try:
                        stop_payloads.append(json.loads(raw))
                    except json.JSONDecodeError:
                        stop_payloads.append({"_raw": raw})
                    route.continue_()

                page.route("**/api/stop", _capture_stop)

                # Wait for all four surfaces to show Stop
                for sel in ("#liveStopBtn", "#activityStopBtn", "#planStopBtn", "#sendBtn"):
                    page.wait_for_selector(sel, state="visible", timeout=10000)
                    assert page.locator(sel).inner_text().strip() == "Stop", sel
                    assert not page.locator(sel).is_disabled(), sel

                # First pointer click on LiveStreamDrawer Stop button
                page.click("#liveStopBtn")

                # Immediately verify local cancelled_at was stamped and NO premature Force stop flash
                snap = page.evaluate("""() => {
                  const j = window.PDC && window.PDC.S && window.PDC.S.status && window.PDC.S.status.job;
                  const ids = ['#liveStopBtn', '#activityStopBtn', '#planStopBtn', '#sendBtn'];
                  return {
                    cancelled: !!(j && j.cancelled),
                    cancelled_at: j ? Number(j.cancelled_at || 0) : 0,
                    labels: Object.fromEntries(ids.map(s => [s, document.querySelector(s)?.textContent?.trim() || ''])),
                  };
                }""")
                assert snap["cancelled"] is True
                assert snap["cancelled_at"] > 0
                for sel, lbl in snap["labels"].items():
                    assert lbl != "Force stop", (sel, lbl)

                # Wait 1 frame for rAF emit() to paint "Stopping…" on all 4 surfaces
                page.wait_for_function(
                    """() => ['#liveStopBtn', '#activityStopBtn', '#planStopBtn', '#sendBtn'].every((s) => {
                      const el = document.querySelector(s);
                      return el && el.textContent.trim() === 'Stopping\\u2026';
                    })""",
                    timeout=1000,
                )

                page.wait_for_timeout(150)
                assert len(stop_payloads) >= 1
                assert stop_payloads[0] == {}, stop_payloads

                # Wait past 2s threshold: all 4 buttons stay visible and become enabled "Force stop"
                page.wait_for_function(
                    """() => ['#liveStopBtn', '#activityStopBtn', '#planStopBtn', '#sendBtn'].every((s) => {
                      const el = document.querySelector(s);
                      return el && !el.disabled && el.textContent.trim() === 'Force stop';
                    })""",
                    timeout=5000,
                )

                # Click Force stop from PlanPane (#planStopBtn) and verify { force: true }
                page.click("#planStopBtn")
                page.wait_for_function(
                    "() => !(window.PDC && window.PDC.S && window.PDC.S.status && window.PDC.S.status.job)",
                    timeout=5000,
                )
                assert any(p.get("force") is True for p in stop_payloads), stop_payloads

                # Composer #sendBtn is back to idle primary button (not wedged)
                assert not page.locator("#sendBtn").is_disabled()
                assert page.locator("#sendBtn").inner_text().strip() != "Force stop"
                assert not errors, errors
            finally:
                browser.close()
    finally:
        release.set()
        job.done_event.wait(2.0)


@requires_pw
def test_playwright_pointer_force_stop_via_activity_and_composer_sendbtn(gui, tmp_path):
    """Verify ActivityPane #activityStopBtn and Composer #sendBtn both dispatch Force stop."""
    from playwright.sync_api import sync_playwright

    _setup_project(gui, tmp_path)
    base = f"http://127.0.0.1:{gui.port}/"
    errors: list[str] = []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            for surface_sel in ("#activityStopBtn", "#sendBtn"):
                job, release = _spawn_stuck_job("task", f"Test {surface_sel}")
                stop_payloads: list[dict] = []
                try:
                    page = _open_page(browser, base, errors)
                    page.route(
                        "**/api/stop",
                        lambda route: (
                            stop_payloads.append(json.loads(route.request.post_data or "{}")),
                            route.continue_(),
                        ),
                    )
                    page.wait_for_selector(surface_sel, state="visible", timeout=10000)
                    page.click(surface_sel)
                    page.wait_for_function(
                        "(sel) => document.querySelector(sel)?.textContent?.trim() === 'Stopping\\u2026'",
                        arg=surface_sel,
                        timeout=1000,
                    )
                    page.wait_for_function(
                        "(sel) => { const el = document.querySelector(sel); return el && !el.disabled && el.textContent.trim() === 'Force stop'; }",
                        arg=surface_sel,
                        timeout=5000,
                    )
                    page.click(surface_sel)
                    page.wait_for_function(
                        "() => !(window.PDC && window.PDC.S && window.PDC.S.status && window.PDC.S.status.job)",
                        timeout=5000,
                    )
                    assert stop_payloads[0] == {}, stop_payloads
                    assert any(x.get("force") is True for x in stop_payloads), stop_payloads
                    page.close()
                finally:
                    release.set()
                    job.done_event.wait(2.0)
            assert not errors, errors
        finally:
            browser.close()


# --------------------------------------------------------------------------- #
# Playwright: Keyboard Esc Stop + Force Stop (< 1s UI dispatch)               #
# --------------------------------------------------------------------------- #

@requires_pw
def test_playwright_keyboard_esc_stop_and_force_stop_under_1s(gui, tmp_path):
    from playwright.sync_api import sync_playwright

    _setup_project(gui, tmp_path)
    base = f"http://127.0.0.1:{gui.port}/"
    errors: list[str] = []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            for focus_input in (False, True):
                job, release = _spawn_stuck_job("task", "Esc stop test")
                stop_events: list[tuple[float, dict]] = []
                try:
                    page = _open_page(browser, base, errors)
                    page.route(
                        "**/api/stop",
                        lambda route: (
                            stop_events.append((
                                time.monotonic(),
                                json.loads(route.request.post_data or "{}"),
                            )),
                            route.continue_(),
                        ),
                    )
                    page.wait_for_selector("#sendBtn", state="visible", timeout=10000)
                    page.wait_for_function(
                        "() => document.querySelector('#sendBtn')?.textContent?.trim() === 'Stop'",
                        timeout=10000,
                    )

                    if focus_input:
                        page.click("#input")
                    else:
                        page.click("#activityPanel h2")

                    t0 = time.monotonic()
                    page.keyboard.press("Escape")
                    page.wait_for_function(
                        "() => document.querySelector('#sendBtn')?.textContent?.trim() === 'Stopping\\u2026'",
                        timeout=1000,
                    )
                    deadline = time.monotonic() + 1.0
                    while not stop_events and time.monotonic() < deadline:
                        page.wait_for_timeout(30)
                    assert len(stop_events) == 1, f"expected 1 stop call on Esc, got {stop_events}"
                    assert (stop_events[0][0] - t0) < 1.0
                    assert stop_events[0][1] == {}

                    # Wait for Force stop threshold, then press Esc again
                    page.wait_for_function(
                        "() => document.querySelector('#sendBtn')?.textContent?.trim() === 'Force stop'",
                        timeout=5000,
                    )
                    if focus_input:
                        page.click("#input")
                    t1 = time.monotonic()
                    page.keyboard.press("Escape")
                    page.wait_for_function(
                        "() => !(window.PDC && window.PDC.S && window.PDC.S.status && window.PDC.S.status.job)",
                        timeout=5000,
                    )
                    force_calls = [ev for ev in stop_events if ev[1].get("force") is True]
                    assert len(force_calls) == 1, stop_events
                    assert (force_calls[0][0] - t1) < 1.0
                    assert not page.locator("#input").is_disabled()
                    assert not page.locator("#sendBtn").is_disabled()
                    page.close()
                finally:
                    release.set()
                    job.done_event.wait(2.0)
            assert not errors, errors
        finally:
            browser.close()


# --------------------------------------------------------------------------- #
# Playwright: Honest non-LLM job phase labels in LiveStreamDrawer             #
# --------------------------------------------------------------------------- #

@requires_pw
def test_playwright_non_llm_jobs_honest_phase_labels(gui, tmp_path):
    from playwright.sync_api import sync_playwright

    _setup_project(gui, tmp_path)
    base = f"http://127.0.0.1:{gui.port}/"
    errors: list[str] = []

    expected = [
        ("project", "Opening project & refreshing index..."),
        ("index", "Building structural index..."),
        ("check", "Checking model server..."),
        ("calibrate", "Calibrating model..."),
        ("benchmark", "Running benchmark..."),
    ]

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = _open_page(browser, base, errors)
            for idx, (kind, label) in enumerate(expected, start=1):
                _job, release = _spawn_stuck_job(kind, f"{kind} job")
                try:
                    page.wait_for_function(
                        "(want) => document.querySelector('#liveStreamDrawer .live-phase')?.textContent?.includes(want)",
                        arg=label,
                        timeout=5000,
                    )
                    drawer_text = page.locator("#liveStreamDrawer").inner_text()
                    assert "Waiting for the model..." not in drawer_text, (kind, drawer_text)
                    assert "0 tok" not in drawer_text, (kind, drawer_text)
                finally:
                    release.set()
                    page.wait_for_function(
                        "() => !(window.PDC && window.PDC.S && window.PDC.S.status && window.PDC.S.status.job)",
                        timeout=5000,
                    )
            assert not errors, errors
        finally:
            browser.close()


# --------------------------------------------------------------------------- #
# Playwright: W089 terminal_status & W020 non-sensitive desktop notifications #
# --------------------------------------------------------------------------- #

@requires_pw
def test_playwright_hidden_tab_terminal_status_notifications_w089_and_w020(gui, tmp_path):
    from playwright.sync_api import sync_playwright

    _setup_project(gui, tmp_path)
    base = f"http://127.0.0.1:{gui.port}/"
    errors: list[str] = []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = _open_page(browser, base, errors)
            # Stub hidden tab + Notification capture
            page.evaluate("""() => {
              window.__NOTIFS__ = [];
              Object.defineProperty(document, 'hidden', { value: true, configurable: true });
              window.Notification = function(title, opts) {
                window.__NOTIFS__.push({ title, body: (opts && opts.body) || '' });
              };
              window.Notification.permission = 'granted';
              window.PDC.S.ui.webAlerts = true;
            }""")

            cases = [
                ({"terminal_status": "failed", "error": ""}, "Run failed"),
                ({"terminal_status": "cancelled", "error": ""}, "Run stopped"),
                ({"terminal_status": "partial", "error": ""}, "Run partial"),
                ({"terminal_status": "blocked", "error": ""}, "Run blocked"),
                ({"terminal_status": "done", "error": ""}, "Run finished"),
            ]

            # Serve a single controlled state rather than a FIFO queue: boot
            # and SSE-driven background /api/state polls must not steal the
            # scripted active/ended payloads out from under the test.
            current_state = [{
                "session_id": "gui-default",
                "root": str(tmp_path / "proj"),
                "job": None,
                "error": "",
                "engine": {"phase": "done"},
                "threads": [],
                "gui_sessions": [],
            }]

            def _serve_state(route):
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(current_state[0]),
                )

            page.route("**/api/state*", _serve_state)

            def _drive_until_notified(active_state, ended_state, job_id,
                                      deadline_s=15.0):
                """Drive the active->ended transition until the desktop
                notification for the ended job fires, then return it.

                The boot ``/api/snapshot`` is not routed, so under CPU load its
                baseline (``job: null``) response can resolve between the two
                ``refreshState`` calls and reset ``RT.lastJobId`` to 0, which
                silently disables ``justEnded`` so the ended transition fires no
                notification (the W089/W020 terminal alerts).  Re-seeding the
                active job restores ``RT.lastJobId``; retry within the overall
                deadline until the notification lands.  Explicit interval
                polling keeps the waits deterministic for the stub-hidden tab
                (rAF polling is throttled/paused there).
                """
                deadline = time.monotonic() + deadline_s
                last_err = None
                while time.monotonic() < deadline:
                    current_state[0] = active_state
                    page.evaluate("() => window.PDC.refreshState()")
                    try:
                        page.wait_for_function(
                            "(id) => window.PDC.S.status.job "
                            "&& window.PDC.S.status.job.id === id",
                            arg=job_id, timeout=2000, polling=100)
                    except Exception as exc:  # late-snapshot race; re-seed
                        last_err = exc
                        continue
                    before_n = page.evaluate("() => window.__NOTIFS__.length")
                    current_state[0] = ended_state
                    page.evaluate("() => window.PDC.refreshState()")
                    try:
                        page.wait_for_function(
                            "(n) => window.__NOTIFS__.length > n",
                            arg=before_n, timeout=2500, polling=100)
                    except Exception as exc:  # late-snapshot race; re-seed
                        last_err = exc
                        continue
                    return page.evaluate(
                        "() => window.__NOTIFS__[window.__NOTIFS__.length - 1]")
                raise AssertionError(
                    f"terminal notification never fired for job {job_id}: "
                    f"{last_err}")

            for idx, (term_fields, expected_substr) in enumerate(cases, start=100):
                base_state = {
                    "session_id": "gui-default",
                    "root": str(tmp_path / "proj"),
                    "error": "",
                    "engine": {"phase": "gather"},
                    "threads": [],
                    "gui_sessions": [],
                }
                active_state = {
                    **base_state,
                    "job": {
                        "id": idx, "kind": "task", "title": "Secret task",
                        "started": time.time(), "cancelled": False, "cancelled_at": 0,
                        "live_reasoning": "", "live_content": "",
                        "live_tokens": 0, "live_tok_per_sec": 0,
                        "stream_phase": "", "tool_timeline": [], "subagents": [],
                    },
                }
                ended_state = {
                    **base_state,
                    "job": None,
                    "engine": {"phase": "done"},
                    **term_fields,
                }
                last = _drive_until_notified(active_state, ended_state, idx)
                assert expected_substr in last["title"], (term_fields, last)
                if term_fields["terminal_status"] != "done":
                    assert "Completed" not in last["title"]
                    assert "Run finished" not in last["title"]
                    doc_title = page.evaluate("() => document.title")
                    assert doc_title.startswith("\u26A0 "), doc_title

            # W020: raw error paths & permission action_summary must NEVER leak to desktop Notification
            secret_notif = _drive_until_notified(
                {
                    "session_id": "gui-default",
                    "root": str(tmp_path / "proj"),
                    "job": {
                        "id": 999, "kind": "task", "title": "Edit /Users/alice/secret/.env",
                        "started": time.time(), "cancelled": False, "cancelled_at": 0,
                        "live_reasoning": "", "live_content": "",
                        "live_tokens": 0, "live_tok_per_sec": 0,
                        "stream_phase": "", "tool_timeline": [], "subagents": [],
                    },
                    "error": "",
                    "engine": {"phase": "gather"},
                    "threads": [],
                    "gui_sessions": [],
                },
                {
                    "session_id": "gui-default",
                    "root": str(tmp_path / "proj"),
                    "job": None,
                    "error": "/Users/alice/secret/repo.py: Token sk-secret-123456 failed",
                    "terminal_status": "failed",
                    "engine": {"phase": "done"},
                    "threads": [],
                    "gui_sessions": [],
                },
                999,
            )
            assert "Run failed" in secret_notif["title"]
            combined = secret_notif["title"] + " " + secret_notif["body"]
            assert "/Users/alice" not in combined
            assert "sk-secret" not in combined
            assert "repo.py" not in combined

            # Permission request W020 check
            before_n = page.evaluate("() => window.__NOTIFS__.length")
            current_state[0] = {
                "session_id": "gui-default",
                "root": str(tmp_path / "proj"),
                "job": None,
                "error": "",
                "pending_permission": {
                    "id": "perm-w020",
                    "action_summary": "Write /home/alice/.ssh/authorized_keys",
                    "detail": "cat /home/alice/.env",
                },
                "engine": {"phase": "idle"},
                "threads": [],
                "gui_sessions": [],
            }
            page.evaluate("() => window.PDC.refreshState()")
            page.wait_for_function(
                "(n) => window.__NOTIFS__.length > n",
                arg=before_n,
                timeout=5000,
            )
            perm_notif = page.evaluate("() => window.__NOTIFS__[window.__NOTIFS__.length - 1]")
            perm_combined = perm_notif["title"] + " " + perm_notif["body"]
            assert "/home/alice" not in perm_combined
            assert "authorized_keys" not in perm_combined
            assert not errors, errors
        finally:
            browser.close()


@requires_pw
def test_playwright_w089_real_backend_nonzero_auto_failed(gui, tmp_path):
    """Verify W089 against the REAL /api/state + SSE backend (no /api/state route mock)."""
    from playwright.sync_api import sync_playwright

    proj = _setup_project(gui, tmp_path)
    plan_file = proj / "PLAN.md"
    plan_file.write_text("# Plan\n\n- [ ] failing step\n", encoding="utf-8")
    with core.STATE.lock:
        core.STATE.plan_path = plan_file

    base = f"http://127.0.0.1:{gui.port}/"
    errors: list[str] = []
    allow_finish = threading.Event()
    job_started = threading.Event()

    def _auto_nonzero_worker(j: core.Job):
        with core.STATE.lock:
            core.STATE.phase = "gather"
        job_started.set()
        allow_finish.wait(timeout=5.0)
        with core.STATE.lock:
            core.STATE.phase = "done"
        j.terminal_status = "failed"
        core.STATE.end_job(j, "")

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = _open_page(browser, base, errors)
            page.evaluate("""() => {
              window.__NOTIFS__ = [];
              Object.defineProperty(document, 'hidden', { value: true, configurable: true });
              window.Notification = function(title, opts) {
                window.__NOTIFS__.push({ title, body: (opts && opts.body) || '' });
              };
              window.Notification.permission = 'granted';
              window.PDC.S.ui.webAlerts = true;
            }""")

            job = jobs.spawn("auto", "Nonzero Auto test", _auto_nonzero_worker)
            assert job is not None
            assert job_started.wait(5.0)
            page.wait_for_function(
                "(id) => window.PDC.S.status.job && window.PDC.S.status.job.id === id",
                arg=job.id,
                timeout=5000,
            )

            before_n = page.evaluate("() => window.__NOTIFS__.length")
            allow_finish.set()
            assert job.done_event.wait(5.0)

            page.wait_for_function(
                "(n) => !window.PDC.S.status.job && window.__NOTIFS__.length > n",
                arg=before_n,
                timeout=15000,
            )
            page.wait_for_function(
                "() => document.querySelector('#phaseChip')?.textContent?.trim() === 'Failed'",
                timeout=5000,
            )

            # Verify TopBar, ActivityPane, PlanPane, title badge, and desktop notification
            assert page.locator("#phaseChip").text_content().strip() == "Failed"
            assert page.locator("#activityPanel .panel-head .chip b").text_content().strip() == "failed"
            assert page.locator("#activityPanel .eng-bar .phase").text_content().strip() == "failed"
            assert page.locator("#planTermBadge").text_content().strip() == "Failed"

            notifs = page.evaluate("() => window.__NOTIFS__")
            last = notifs[-1]
            assert "Run failed" in last["title"], last
            assert "Run finished" not in last["title"], last
            assert "Done" not in last["title"], last
            doc_title = page.evaluate("() => document.title")
            assert doc_title.startswith("\u26A0 "), doc_title
            page.close()

            # Fresh page (no RT.lastEndedJob in memory): verify last_job_done === false fallback
            page2 = _open_page(browser, base, errors)
            page2.route(
                "**/api/state*",
                lambda route: route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps({
                        "session_id": "gui-default",
                        "root": str(proj),
                        "job": None,
                        "error": "",
                        "terminal_status": "",
                        "last_job_done": False,
                        "engine": {"phase": "done"},
                        "threads": [],
                        "gui_sessions": [],
                    }),
                ),
            )
            page2.evaluate("() => window.PDC.refreshState()")
            page2.wait_for_function(
                "() => document.querySelector('#phaseChip')?.textContent?.trim() === 'Failed'",
                timeout=5000,
            )
            assert page2.locator("#activityPanel .eng-bar .phase").text_content().strip() == "failed"
            assert page2.locator("#planTermBadge").text_content().strip() == "Failed"
            page2.close()
        finally:
            allow_finish.set()
            browser.close()
    assert not errors, errors


@requires_pw
def test_playwright_w022_plan_editor_stale_save_retains_draft_and_compares(gui, tmp_path):
    """Verify W022: PLAN.md modified externally while GUI editor is open triggers 409,
    retains user draft, compares disk vs draft, and supports reload & explicit overwrite."""
    from playwright.sync_api import sync_playwright

    proj = _setup_project(gui, tmp_path)
    plan_file = proj / "PLAN.md"
    v1_text = "# Plan\n\n- [ ] v1 task\n"
    v2_disk = "# Plan\n\n- [ ] external disk v2\n"
    v3_disk = "# Plan\n\n- [ ] external disk v3\n"
    draft_text = "# Plan\n\n- [ ] user unsaved draft\n"
    plan_file.write_text(v1_text, encoding="utf-8")
    with core.STATE.lock:
        core.STATE.plan_path = plan_file

    base = f"http://127.0.0.1:{gui.port}/"
    errors: list[str] = []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = _open_page(browser, base, errors)
            page.wait_for_selector("#planEditBtn", state="visible", timeout=10000)

            # Open editor on v1 (wait for Preact useEffect to populate #planEdit)
            page.click("#planEditBtn")
            page.wait_for_selector("#planEdit", state="visible", timeout=10000)
            page.wait_for_function(
                "(expected) => document.getElementById('planEdit')?.value === expected",
                arg=v1_text,
                timeout=10000,
            )
            assert page.locator("#planEdit").input_value() == v1_text

            # User writes unsaved draft
            page.locator("#planEdit").fill(draft_text)

            # External editor updates PLAN.md on disk
            plan_file.write_text(v2_disk, encoding="utf-8")

            # User clicks Save -> hits real POST /api/plan -> 409 stale conflict
            page.click("#planSaveBtn")
            page.wait_for_selector("#planConflictBanner", state="visible", timeout=10000)

            # Editor MUST stay open with user's exact unsaved draft intact, disk untouched
            assert page.locator("#planEdit").is_visible()
            assert page.locator("#planEdit").input_value() == draft_text
            assert plan_file.read_text(encoding="utf-8") == v2_disk

            # Comparison panel shows BOTH disk and draft versions
            page.wait_for_selector("#planConflictCompare", state="visible", timeout=10000)
            assert "external disk v2" in page.locator("#planConflictDisk").inner_text()
            assert "user unsaved draft" in page.locator("#planConflictDraft").inner_text()

            # Compare toggle hides & restores comparison
            page.click("#planCompareBtn")
            page.wait_for_selector("#planConflictCompare", state="detached", timeout=10000)
            page.click("#planCompareBtn")
            page.wait_for_selector("#planConflictCompare", state="visible", timeout=10000)

            # Explicit Overwrite commits user's draft cleanly
            page.click("#planOverwriteBtn")
            page.wait_for_selector("#planEdit", state="hidden", timeout=10000)
            assert page.locator("#planConflictBanner").count() == 0
            assert plan_file.read_text(encoding="utf-8") == draft_text

            # Second flow: test Reload disk version after 409
            page.click("#planEditBtn")
            page.wait_for_selector("#planEdit", state="visible", timeout=10000)
            page.wait_for_function(
                "(expected) => document.getElementById('planEdit')?.value === expected",
                arg=draft_text,
                timeout=10000,
            )
            page.locator("#planEdit").fill("# Plan\n\n- [ ] draft to discard\n")
            plan_file.write_text(v3_disk, encoding="utf-8")
            page.click("#planSaveBtn")
            page.wait_for_selector("#planConflictBanner", state="visible", timeout=10000)

            page.click("#planReloadDiskBtn")
            page.wait_for_selector("#planConflictBanner", state="detached", timeout=10000)
            assert page.locator("#planEdit").input_value() == v3_disk
            page.click("#planSaveBtn")
            page.wait_for_selector("#planEdit", state="hidden", timeout=10000)
            assert plan_file.read_text(encoding="utf-8") == v3_disk
            page.close()
        finally:
            browser.close()
    unexpected = [e for e in errors if "409 (Conflict)" not in e]
    assert unexpected == [], unexpected
