"""FUNC-11 (R03-102): Enter with the /btw overlay open routes to /api/btw."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from pedacito import domcheck  # noqa: E402
from test_gui import gui as _shared_gui  # noqa: F401, E402


@pytest.fixture
def gui(_shared_gui):  # noqa: F811
    return _shared_gui


@pytest.mark.skipif(not domcheck.available()[0],
                    reason="Playwright + Chromium not installed")
def test_btw_overlay_enter_uses_btw_path_and_sets_unread_dot(gui):
    from playwright.sync_api import sync_playwright

    status, body = gui.post("/api/settings/setup", {
        "base_url": "http://127.0.0.1:1/v1",
        "model": "test-model",
        "vram_gb": "8",
    })
    assert status == 200 and body.get("ok") is True, body
    pending_routes = []
    requests = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1180, "height": 820})
            page.add_init_script(
                "localStorage.setItem('pedacito_setup_shown','1');")
            page.on("request", lambda req: requests.append(req.url))
            page.route("**/api/btw", lambda route: pending_routes.append(route))
            page.goto(f"http://127.0.0.1:{gui.port}/",
                      wait_until="domcontentloaded", timeout=15000)
            page.wait_for_function(
                "() => window.PDC && PDC.S && PDC.S.statusLoaded === true",
                timeout=15000)
            for _ in range(3):
                if page.locator(".overlay").count() == 0:
                    break
                page.keyboard.press("Escape")
                page.wait_for_timeout(80)
            page.click("#btwBtn")
            page.wait_for_selector("#btwOverlay", state="visible",
                                   timeout=5000)
            page.fill("#input", "Reply with BTW_READY")
            page.press("#input", "Enter")
            page.wait_for_function(
                "() => window.PDC.S.btw.busy === true", timeout=5000)
            assert pending_routes, requests
            # Close the overlay before the side answer lands: the landed
            # answer must set the unread dot without entering the transcript.
            page.click("#btwOverlay button[aria-label='Close']")
            page.wait_for_selector("#btwOverlay", state="detached",
                                   timeout=5000)
            pending_routes[0].fulfill(
                status=200,
                content_type="application/json",
                body='{"ok":true,"question":"Reply with BTW_READY",'
                     '"answer":"BTW_READY","model":"fake","error":""}')
            page.wait_for_selector("#btwBtn .btw-dot", timeout=5000)
            assert not any("/api/chat" in url for url in requests), requests
            assert not any("/api/delegation/preflight" in url
                           for url in requests), requests
            assert not any("BTW_READY" in str(m.get("text") or "")
                           for m in page.evaluate("() => PDC.S.msgs")), (
                               page.evaluate("() => PDC.S.msgs"))
        finally:
            browser.close()
