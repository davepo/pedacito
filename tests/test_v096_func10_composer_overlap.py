"""FUNC-10 (R03-105): Send and Refine must not overlap; Refine hits its API."""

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
def test_refine_control_is_not_covered_by_send_and_reaches_refine_api(
        gui, tmp_path):
    from playwright.sync_api import sync_playwright

    status, body = gui.post("/api/settings/setup", {
        "base_url": "http://127.0.0.1:1/v1",
        "model": "test-model",
        "vram_gb": "8",
    })
    assert status == 200 and body.get("ok") is True, body
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "alpha.py").write_text('def alpha_value():\n    return "ALPHA"\n',
                                   encoding="utf-8")
    st, _ = gui.post("/api/project", {"path": str(proj), "profile": ""})
    assert st in (200, 202)
    assert gui.wait_idle()
    requests = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1180, "height": 820})
            page.add_init_script(
                "localStorage.setItem('pedacito_setup_shown','1');")
            page.on("request", lambda req: requests.append(req.url))
            page.route("**/api/spec/refine", lambda route: route.fulfill(
                status=200, content_type="application/json",
                body='{"ok":true,"refined":"## Refined spec",'
                     '"original":"Add a greeting",'
                     '"contracts":[]}'))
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
            page.fill("#input", "Add a greeting to alpha.py")
            geo = page.evaluate("""() => {
                const s = document.getElementById('sendBtn')
                    .getBoundingClientRect();
                const r = document.getElementById('refineBtn')
                    .getBoundingClientRect();
                const at = document.elementFromPoint(
                    r.left + r.width / 2, r.top + r.height / 2);
                const overlap = !(s.right <= r.left || r.right <= s.left
                    || s.bottom <= r.top || r.bottom <= s.top);
                return {
                    send: {left: s.left, right: s.right, top: s.top, bottom: s.bottom},
                    refine: {left: r.left, right: r.right, top: r.top, bottom: r.bottom},
                    overlap,
                    hitId: at ? at.id : '',
                };
            }""")
            assert geo["overlap"] is False, geo
            assert geo["hitId"] == "refineBtn", geo
            with page.expect_request(
                    lambda req: req.url.endswith("/api/spec/refine")) as got:
                page.click("#refineBtn")
            assert got.value.method == "POST"
            page.wait_for_function(
                "() => document.getElementById('input').value"
                " === '## Refined spec'", timeout=5000)
            assert not any("/api/chat" in url for url in requests), requests
        finally:
            browser.close()
