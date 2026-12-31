"""WP-91000 Slice 1B: GUI Send button & Enter key regression in a fresh chat tab.

The v0.9.9 launch blocker: on default config settings the first-run setup
modal auto-opens in a brand-new chat tab, and the shared
``body.modal-open #shell { pointer-events: none }`` rule killed the composer
even though ``syncModalChrome`` intentionally leaves the shell interactive
for auto-setup (soft) modals — Send clicks went dead behind the backdrop and
the composer could not be clicked into focus, so Enter died with it.

These tests drive the real page with Playwright/Chromium and verify that both
submit paths dispatch a prompt cleanly: (1) on a fresh tab with the auto-setup
modal still open, (2) after the modal is closed, and (3) in a brand-new chat
tab. Skips when Playwright/Chromium is not installed.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from pedacito import domcheck  # noqa: E402

# ruff: noqa: F811
from test_gui import gui as _shared_gui  # noqa: F401, E402

_HAS_PW = domcheck.available()[0]
requires_pw = pytest.mark.skipif(
    not _HAS_PW, reason="Playwright + Chromium not installed")

RECORD_CALLS = """() => {
  window.__apiCalls = [];
  const orig = window.PDC.api;
  window.PDC.api = (path, body, method) => {
    window.__apiCalls.push(String(path));
    return orig(path, body, method);
  };
}"""

CALLS = "() => window.__apiCalls || []"


from contextlib import contextmanager


@contextmanager
def _open_page(gui):
    """One fresh headless Chromium page on the shared GUI server."""
    pw = pytest.importorskip("playwright.sync_api")
    with pw.sync_playwright() as driver:
        if not Path(driver.chromium.executable_path).exists():
            pytest.skip("Chromium unavailable")
        browser = driver.chromium.launch(headless=True)
        page = browser.new_page()
        page.set_default_timeout(10000)
        page.goto(f"http://127.0.0.1:{gui.port}/")
        page.wait_for_function("() => document.getElementById('input') != null")
        page.wait_for_function(
            "() => window.PDC && window.PDC.S && window.PDC.S.statusLoaded "
            "&& window.PDC.RT && window.PDC.RT.identityResolved", timeout=10000)
        try:
            yield page
        finally:
            browser.close()


def _wait_chat_dispatched(page, timeout_s: float = 15.0) -> list[str]:
    """Wait until a prompt dispatch is visible in the recorded API calls."""
    deadline = time.monotonic() + timeout_s
    calls = []
    while time.monotonic() < deadline:
        calls = page.evaluate(CALLS)
        if "/api/chat" in calls:
            return calls
        time.sleep(0.25)
    return calls


def _wait_job_idle(page, timeout_s: float = 20.0) -> bool:
    """Wait until the backend has no active job.

    While a job is active the Send button is a Stop button by design, so the
    send-click assertions must wait for the (model-less, failing) run of the
    previous dispatch to settle first."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        idle = page.evaluate(
            "() => fetch('/api/state').then((r) => r.json())"
            ".then((s) => !s.job)")
        if idle:
            return True
        time.sleep(0.4)
    return False


def _dismiss_auto_setup_modal(page) -> None:
    """Wait for the auto-setup modal (it opens on the first status load under
    default config) and dismiss it, so later composer/tab clicks are not
    intercepted by the dialog box."""
    page.wait_for_function(
        "() => !!(document.querySelector('.overlay') "
        "&& document.querySelector('.overlay.soft'))", timeout=10000)
    page.evaluate(
        "() => { const b = document.querySelector("
        "'.overlay button[aria-label=Close]'); if (b) b.click(); }")
    page.wait_for_function("() => !document.querySelector('.overlay')",
                           timeout=5000)


@pytest.fixture
def gui(_shared_gui):  # noqa: F811
    return _shared_gui


@requires_pw
def test_send_click_and_enter_dispatch_with_auto_setup_modal_open(gui):
    """The fresh-tab onboarding modal must not eat keyboard submit.

    Default config => `needs_setup` auto-opens the settings modal once per
    browser tab. The dialog box may legitimately cover the composer, but the
    composer must stay focusable and Enter must still dispatch (WP-91000 fix:
    the soft modal leaves the shell interactive and the backdrop
    click-through, so the prompt is never trapped behind the modal).
    """
    with _open_page(gui) as page:
        # The auto-setup (soft) modal opens on the first status load.
        page.wait_for_function("() => !!document.querySelector('.overlay')",
                               timeout=10000)
        page.evaluate(RECORD_CALLS)
        # The composer stays focusable and Enter dispatches with the modal up
        # (the dialog box never traps keyboard focus away from the composer).
        page.fill("#input", "fresh tab prompt with modal open")
        page.press("#input", "Enter")
        assert "/api/chat" in _wait_chat_dispatched(page), \
            "Enter did not dispatch a prompt with the auto-setup modal open"
        # Dismiss the onboarding modal and SEND CLICK submits too (the exact
        # v0.9.9 blocker: the soft backdrop used to eat the click entirely).
        page.evaluate(
            "() => { const b = document.querySelector("
            "'.overlay button[aria-label=Close]'); if (b) b.click(); }")
        page.wait_for_function("() => !document.querySelector('.overlay')",
                               timeout=5000)
        assert _wait_job_idle(page), 'the first dispatch never settled'
        page.fill("#input", "fresh tab prompt via send click")
        page.evaluate("() => { window.__apiCalls = []; }")
        page.click("#sendBtn")
        assert "/api/chat" in _wait_chat_dispatched(page), \
            "Send click did not dispatch a prompt after dismissing the modal"


@requires_pw
def test_send_click_and_enter_dispatch_after_closing_onboarding_modal(gui):
    """After the onboarding modal is dismissed both submit paths still work."""
    with _open_page(gui) as page:
        _dismiss_auto_setup_modal(page)
        page.evaluate(RECORD_CALLS)
        page.fill("#input", "prompt after modal closed")
        page.press("#input", "Enter")
        assert "/api/chat" in _wait_chat_dispatched(page), \
            "Enter did not dispatch a prompt after closing the onboarding modal"
        assert _wait_job_idle(page), 'the first dispatch never settled'
        page.fill("#input", "prompt after modal closed via send click")
        page.evaluate("() => { window.__apiCalls = []; }")
        page.click("#sendBtn")
        assert "/api/chat" in _wait_chat_dispatched(page), \
            "Send click did not dispatch a prompt after closing the onboarding modal"


@requires_pw
def test_send_dispatch_in_brand_new_chat_tab(gui, tmp_path):
    """A brand-new chat tab (+ New Tab) submits a typed prompt cleanly."""
    proj = tmp_path / "send_tab_project"
    proj.mkdir()
    (proj / "app.py").write_text("print('hi')\n", encoding="utf-8")
    status, body = gui.post("/api/project", {"path": str(proj), "profile": ""})
    assert status in (200, 202), body
    gui.wait_idle()
    with _open_page(gui) as page:
        _dismiss_auto_setup_modal(page)
        page.click("#newGuiSession")
        page.wait_for_function(
            "() => document.querySelectorAll('#sessionTabs .sess-tab').length "
            "> 1"
            " || document.querySelectorAll('#sessionTabs [data-session-id]')"
            ".length > 1", timeout=10000)
        page.wait_for_function(
            "() => window.PDC && window.PDC.S && window.PDC.S.statusLoaded "
            "&& window.PDC.RT && window.PDC.RT.identityResolved "
            "&& window.PDC.S.activeSessionId "
            "&& window.PDC.S.activeSessionId !== 'gui-default'", timeout=10000)
        page.evaluate(RECORD_CALLS)
        page.fill("#input", "prompt in a brand-new chat tab")
        page.press("#input", "Enter")
        assert "/api/chat" in _wait_chat_dispatched(page), \
            "Enter did not dispatch a prompt in a brand-new chat tab"
        assert _wait_job_idle(page), 'the first dispatch never settled'
        page.fill("#input", "brand-new chat tab via send click")
        page.evaluate("() => { window.__apiCalls = []; }")
        page.click("#sendBtn")
        assert "/api/chat" in _wait_chat_dispatched(page), \
            "Send click did not dispatch a prompt in a brand-new chat tab"
