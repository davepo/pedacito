"""WP-9905A self-hosting GUI regressions (Plan 05 launch bugs).

Three bugs caught while dogfooding the GUI on its own repo:

A. Plan pane persistence: a stale ``STATE.plan_path`` (a planner revision
   archived/removed after a run) made ``/api/plan`` report "no plan", Save
   404 and Clear Plan a silent no-op; a lost editor element could also wipe
   PLAN.md with an empty Save.
B. The composer wedged after a ``plan_check_failed`` abort: a settled job
   must always release Send/Enter immediately.
C. Browser-level regressions for the exact UI flow (Playwright, skipped only
   when Chromium is genuinely unavailable) plus always-run backend/static
   coverage so the persistence guarantees are checked without a browser.
"""
from __future__ import annotations

import hashlib
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from pedacito.gui import core, server as gui_server  # noqa: E402
from test_gui import gui as _shared_gui  # noqa: F401,E402  (pytest fixture re-export)


@pytest.fixture
def gui(_shared_gui):  # noqa: F811  (local re-export of the shared fixture)
    yield _shared_gui

STATIC = (Path(__file__).resolve().parents[1] / "pedacito" / "gui" / "static")

try:
    from pedacito import domcheck
    _HAS_PW = domcheck.available()[0]
except Exception:                                    # pragma: no cover
    _HAS_PW = False
requires_pw = pytest.mark.skipif(
    not _HAS_PW, reason="Playwright + Chromium not installed")


# --------------------------------------------------------------- helpers -----

def _default_config(gui):
    status, body = gui.post("/api/settings/setup", {
        "base_url": "http://127.0.0.1:1/v1", "model": "tiny", "vram_gb": "8"})
    assert status == 200 and body["ok"], body


def _open_project(gui, name="proj"):
    root = gui.tmp / name
    root.mkdir(parents=True, exist_ok=True)
    (root / "index.html").write_text("<h1>Jane</h1>\n", encoding="utf-8")
    status, body = gui.post("/api/project", {"path": str(root), "profile": ""})
    assert status == 202 and body["ok"], body
    assert gui.wait_idle(30)
    return root


def _write_plan(root: Path, goal: str, tasks=("task a",)) -> Path:
    plan = root / "PLAN.md"
    plan.write_text(
        "# Plan\n\nGoal: " + goal + "\n\n"
        + "".join("- [ ] " + t + "\n" for t in tasks), encoding="utf-8")
    return plan


def _ghost_pointer(root: Path) -> Path:
    """A removed planner-revision file the state pointer still references."""
    ghost = root / ".pedacito" / "plans" / "ghost.md"
    ghost.parent.mkdir(parents=True, exist_ok=True)
    ghost.write_text("# Plan\n\nGoal: ghost\n\n- [ ] ghost task\n",
                     encoding="utf-8")
    with core.STATE.lock:
        core.STATE.plan_path = ghost
    ghost.unlink()
    return ghost


# ------------------------------------------------- backend persistence (A) ---

def test_plan_payload_falls_back_when_plan_path_is_stale(gui):
    """A stale STATE.plan_path must never hide the active PLAN.md (the pane
    used to render as if there were no plan at all)."""
    _default_config(gui)
    root = _open_project(gui)
    plan = _write_plan(root, "g")
    _ghost_pointer(root)
    status, payload = gui.get("/api/plan")
    assert status == 200
    assert payload["exists"] is True, payload
    assert payload["path"] == plan.name, payload
    assert payload["version"] == hashlib.sha256(
        plan.read_bytes()).hexdigest()
    state = gui.get("/api/state")[1]
    assert state["plan"]["exists"] is True
    # A GET must not silently repoint STATE.plan_path (only reads fall back).
    with core.STATE.lock:
        assert core.STATE.plan_path is not None


def test_plan_save_and_clear_persist_with_stale_plan_path(gui):
    """Save must write the live PLAN.md (not 404 on the ghost) and Clear must
    actually remove it and refresh the pane to "no plan"."""
    _default_config(gui)
    root = _open_project(gui)
    plan = _write_plan(root, "g")
    _ghost_pointer(root)
    status, payload = gui.get("/api/plan")
    assert payload["exists"] is True
    # Save with the version the client loaded -> 200, new version token.
    new_text = plan.read_text(encoding="utf-8") + "- [ ] task b\n"
    status, body = gui.post("/api/plan", {
        "text": new_text, "version": payload["version"]})
    assert status == 200 and body["ok"], body
    assert plan.read_text(encoding="utf-8") == new_text
    assert body["version"] == hashlib.sha256(plan.read_bytes()).hexdigest()
    # Stale version -> 409 conflict carrying the disk version + text.
    status, body = gui.post("/api/plan", {
        "text": "overwritten!", "version": payload["version"]})
    assert status == 409 and body["stale"] is True, body
    assert body["current_version"] != body["expected_version"]
    assert "task b" in body["current_text"]
    # Clear (archive default) removes the file and the pane refreshes.
    status, body = gui.post("/api/plan/clear", {})
    assert status == 200 and body["ok"] and body["cleared"] is True, body
    assert not plan.exists()
    assert gui.get("/api/plan")[1]["exists"] is False
    assert gui.get("/api/state")[1]["plan"]["exists"] is False
    with core.STATE.lock:
        assert core.STATE.plan_path is None
        assert core.STATE.plan_issues == []
    archived = list((root / ".pedacito" / "plans" / "archive").glob(
        "*-PLAN.md"))
    assert archived and "task b" in archived[0].read_text(encoding="utf-8")


def test_plan_clear_purge_deletes_without_archive(gui):
    """`purge` (delete, no archive) also persists: the file is gone and the
    pane refreshes to no plan."""
    _default_config(gui)
    root = _open_project(gui)
    plan = _write_plan(root, "g")
    status, body = gui.post("/api/plan/clear", {"purge": True})
    assert status == 200 and body["ok"] and body["cleared"] is True, body
    assert not plan.exists()
    assert not (root / ".pedacito" / "plans" / "archive").exists()
    assert gui.get("/api/plan")[1]["exists"] is False


def test_plan_save_clear_persist_with_protected_paths(gui):
    """Under a protect-config posture the plan flows must keep persisting to
    the project plan file and never touch the protected configuration."""
    _default_config(gui)
    root = _open_project(gui)
    plan = _write_plan(root, "g")
    protected = gui.tmp / "protected-config"
    protected.mkdir(parents=True, exist_ok=True)
    (protected / "settings.toml").write_text("[x]\n", encoding="utf-8")
    with core.STATE.lock:
        core.STATE.cfg.protected_paths = (str(protected),)
    try:
        status, payload = gui.get("/api/plan")
        assert payload["exists"] is True
        status, body = gui.post("/api/plan", {
            "text": "# Plan\n\nGoal: protected\n\n- [ ] t1\n",
            "version": payload["version"]})
        assert status == 200 and body["ok"], body
        assert "Goal: protected" in plan.read_text(encoding="utf-8")
        status, body = gui.post("/api/plan/clear", {})
        assert status == 200 and body["ok"] and body["cleared"] is True, body
        assert not plan.exists()
        assert gui.get("/api/plan")[1]["exists"] is False
        # The protected config was never touched.
        assert (protected / "settings.toml").read_text(
            encoding="utf-8") == "[x]\n"
    finally:
        with core.STATE.lock:
            core.STATE.cfg.protected_paths = ()


def test_plan_payload_reports_no_plan_without_root(gui):
    """No project open: both /api/plan and the state snapshot report a clean
    empty payload instead of a stale pointer."""
    payload = gui_server.plan_payload()
    assert payload["exists"] is False and payload["path"] == ""


# ------------------------------------------------------- static source (A/B) --

def test_plan_editor_never_saves_from_a_missing_element():
    src = (STATIC / "views" / "plan.js").read_text(encoding="utf-8")
    assert "let planDraft = '';" in src
    assert "planEdit.current ? planEdit.current.value : planDraft" in src
    # A missing editor with an empty draft must not wipe the plan on disk.
    assert "!planDraft && planBaseText" in src
    assert "oninput=${(e) => { planDraft = e.target.value; }}" in src


def test_clear_plan_surfaces_transport_failures_via_toast():
    src = (STATIC / "views" / "plan.js").read_text(encoding="utf-8")
    clear_at = src.index("function clearPlan()")
    block = src[clear_at:clear_at + 1400]
    assert "Could not clear the plan." in block
    assert "}, () => {" in block          # rejection handler (no silent catch)
    # The palette's Clear Plan action mirrors the same guarantee: a rejection
    # toasts the localized error instead of dying silently.
    pal = (STATIC / "views" / "palette.js").read_text(encoding="utf-8")
    pal_at = pal.index("function clearPlanAction()")
    pal_block = pal[pal_at:pal_at + 1200]
    assert "}, () => {" in pal_block
    assert "Could not clear the plan." in pal_block
    assert "loadPlan();" in pal_block     # success refreshes plan state


def test_job_end_resets_composer_send_state():
    src = (STATIC / "app.js").read_text(encoding="utf-8")
    at = src.index("RT.bindCoreSseHandlers = ")
    block = src[at:at + 3000]
    assert "sendInFlight = pendingSubmit = null;" in block
    assert "S.ui.preflightBusy = S.ui.steeringBusy = false;" in block
    assert "S.ui.modeConfirm = null;" in block


def test_plan_routes_fall_back_to_the_configured_plan_file():
    routes = (Path(__file__).resolve().parents[1] / "pedacito" / "gui"
              / "routes" / "jobs.py").read_text(encoding="utf-8")
    assert "not Path(path).exists()" in routes


# --------------------------------------------- browser regression (B + A) ----

@requires_pw
def test_plan_check_failed_abort_then_clear_edit_save_send(gui, monkeypatch):
    """The exact UI flow after a plan_check_failed abort: Clear Plan removes
    the file and empties the pane, Edit -> Save persists, and Send/Enter are
    immediately usable for the next prompt."""
    from playwright.sync_api import sync_playwright

    _default_config(gui)
    root = _open_project(gui)
    plan = _write_plan(root, "g", tasks=("task a", "task b"))
    hits: list[str] = []
    errors: list[str] = []

    def failed_abort(job):           # the real post-abort shape run_auto makes
        with core.STATE.lock:
            core.STATE.plan_issues = [{
                "code": "path_escape", "severity": "error", "task_index": 1,
                "file": "PLAN.md", "symbol": "",
                "message": "path escape blocked: /.ssh"}]
        job.stop_reason = ("Plan check blocked execution: "
                           "path escape blocked: /.ssh")
        job.terminal_status = "failed"

    from pedacito.gui import jobs as gui_jobs
    job = gui_jobs.spawn("auto", "running the plan", failed_abort)
    assert job is not None
    assert gui.wait_idle(30)
    state = gui.get("/api/state")[1]
    assert state["terminal_status"] == "failed"
    assert len(state["plan_issues"]) == 1
    assert state["job"] is None                 # slot released -> no wedge

    base = f"http://127.0.0.1:{gui.port}/"
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1400, "height": 900})
            page.on("pageerror", lambda err: errors.append(f"pageerror: {err}"))
            for pattern in ("**/api/chat", "**/api/run", "**/api/auto"):
                page.route(pattern, lambda r: (hits.append(r.request.url),
                                               r.fulfill(
                                                   status=200,
                                                   content_type="application/json",
                                                   body='{"ok": true}'))[1])
            page.route("**/api/delegation/preflight", lambda r: r.fulfill(
                status=200, content_type="application/json",
                body='{"ok": false}'))
            page.route("**/api/security/scan", lambda r: r.fulfill(
                status=200, content_type="application/json",
                body='{"needs_confirmation": false}'))
            page.route("**/api/mode-check", lambda r: r.fulfill(
                status=200, content_type="application/json",
                body='{"mismatch": false}'))
            page.add_init_script(
                "try { sessionStorage.setItem('pedacito_setup_shown', '1'); }"
                " catch (e) {}")
            page.goto(base, wait_until="domcontentloaded", timeout=20000)
            page.wait_for_selector("#planPanel", state="attached",
                                   timeout=20000)
            page.wait_for_function(
                "() => PDC.S && PDC.S.status && PDC.S.status.plan_issues"
                " && PDC.S.status.plan_issues.length", timeout=15000)
            # the abort banner is visible and the composer is usable
            page.wait_for_selector(".plan-issues", state="attached",
                                   timeout=10000)
            send = page.locator("#sendBtn")
            assert send.is_enabled()
            assert page.locator("#input").is_enabled()

            # --- Clear Plan via the UI: file removed, pane -> no plan ---
            # The buttons render once /api/plan has hydrated S.plan and the
            # Preact emit flushes (requestAnimationFrame); wait on the real
            # button id instead of racing get_by_role counts.
            page.wait_for_selector("#planClearBtn", state="visible",
                                   timeout=10000)
            clear_btn = page.locator("#planClearBtn")
            assert clear_btn.count() == 1 and clear_btn.first.is_visible()
            clear_btn.first.click()
            page.wait_for_function(
                "() => PDC.S && PDC.S.plan && PDC.S.plan.exists === false",
                timeout=10000)
            assert not plan.exists()
            assert page.evaluate(
                "PDC.S.ui.planEditing") is False
            with core.STATE.lock:
                assert core.STATE.plan_issues == []
            assert send.is_enabled()

            # --- Edit -> Save persists through the UI ---
            _write_plan(root, "g2", tasks=("task c",))
            page.reload(wait_until="domcontentloaded", timeout=20000)
            page.wait_for_selector("#planPanel", state="attached",
                                   timeout=20000)
            page.wait_for_function(
                "() => PDC.S && PDC.S.plan && PDC.S.plan.exists === true",
                timeout=15000)
            page.click("#planEditBtn")
            page.wait_for_selector("#planEdit", state="visible", timeout=10000)
            page.fill("#planEdit", "# Plan\n\nGoal: edited\n\n- [ ] task d\n")
            page.click("#planSaveBtn")
            page.wait_for_function(
                "() => PDC.S && PDC.S.ui.planEditing === false", timeout=10000)
            assert plan.read_text(
                encoding="utf-8") == "# Plan\n\nGoal: edited\n\n- [ ] task d\n"

            # --- Send button + Enter immediately usable again ---
            page.fill("#input", "next prompt after the plan work")
            page.click("#sendBtn")
            page.wait_for_timeout(800)
            assert hits and "/api/chat" in hits[0], hits
            assert page.evaluate("PDC.S.ui.preflightBusy") is False
            assert page.input_value("#input") == ""
            page.fill("#input", "enter prompt after the plan work")
            page.focus("#input")
            page.keyboard.press("Enter")
            page.wait_for_timeout(800)
            assert len(hits) == 2, hits
        finally:
            browser.close()
    assert errors == [], errors


@requires_pw
def test_external_roots_add_input_survives_state_refresh(gui):
    """Typing a permitted root path must survive a periodic /api/state
    refresh and the Add action must carry the typed value."""
    from playwright.sync_api import sync_playwright

    _default_config(gui)
    _open_project(gui, "roots")
    adds: list[dict] = []
    errors: list[str] = []
    base = f"http://127.0.0.1:{gui.port}/"
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1400, "height": 900})
            page.on("pageerror", lambda err: errors.append(f"pageerror: {err}"))

            def capture(route):
                import json
                body = route.request.post_data or "{}"
                try:
                    adds.append(json.loads(body))
                except ValueError:
                    adds.append({"raw": body})
                route.fulfill(status=200, content_type="application/json",
                              body='{"ok": true, "allowed_read_roots": [],'
                                   ' "allowed_write_roots": [], "grants": []}')

            page.route("**/api/external/roots", capture)
            page.add_init_script(
                "try { sessionStorage.setItem('pedacito_setup_shown', '1'); }"
                " catch (e) {}")
            page.goto(base, wait_until="domcontentloaded", timeout=20000)
            page.wait_for_selector("#externalRoots", state="attached",
                                   timeout=20000)
            page.evaluate(
                "document.getElementById('externalRoots').open = true")
            inp = page.locator("#externalRootAddInput")
            assert inp.count() == 1
            inp.click()
            inp.fill("/tmp/opencode/extra-root")
            assert page.input_value(
                "#externalRootAddInput") == "/tmp/opencode/extra-root"
            # A periodic state refresh must not wipe the typed path.
            page.evaluate("PDC.refreshState && PDC.refreshState()")
            page.wait_for_timeout(1200)
            assert page.input_value(
                "#externalRootAddInput") == "/tmp/opencode/extra-root"
            # Add carries the typed value.
            page.locator("#externalRoots .security-actions button").click()
            page.wait_for_timeout(600)
            assert adds and adds[-1].get("action") == "add", adds
            assert adds[-1].get("value") == "/tmp/opencode/extra-root", adds
        finally:
            browser.close()
    assert errors == [], errors
