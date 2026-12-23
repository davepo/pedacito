"""R03 GUI review-state null guard regression.

When an escalation modal is carried into a new session tab, the next render
can see ``S.review`` truthy (so ``diffMode()`` is ``'collapsed'``) while the
fresh status snapshot has ``s.review == null``.  The diff-pill branch used to
dereference ``s.review.pending`` / ``s.review.files`` unguarded, throwing
``Cannot read properties of null (reading 'pending')`` and failing the turn
render even though the server staged the review.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from pedacito import domcheck  # noqa: E402

# ruff: noqa: F811
from test_gui import gui as _shared_gui  # noqa: F401, E402

_HAS_PW = domcheck.available()[0]
requires_pw = pytest.mark.skipif(
    not _HAS_PW, reason="Playwright + Chromium not installed"
)

_STALE_REVIEW = {
    "id": "rev-stale",
    "pending": True,
    "outcome": "",
    "files": [],
}


@pytest.fixture
def gui(_shared_gui):  # noqa: F811
    return _shared_gui


@requires_pw
@pytest.mark.parametrize("missing", ["null", "undefined"])
def test_diff_pill_renders_when_status_review_is_missing(gui, missing):
    from playwright.sync_api import sync_playwright

    status, body = gui.post("/api/settings/setup", {
        "base_url": "http://127.0.0.1:1/v1",
        "model": "test-model",
        "vram_gb": "8",
    })
    assert status == 200 and body.get("ok") is True, body

    errors: list[str] = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 840})
            page.on("pageerror", lambda err: errors.append(f"pageerror: {err}"))
            page.on("console", lambda msg: errors.append(f"console: {msg.text}")
                    if msg.type == "error" else None)

            def _strip_review(route):
                resp = route.fetch()
                data = resp.json()
                if missing == "null":
                    data["review"] = None
                else:
                    data.pop("review", None)
                route.fulfill(status=resp.status, content_type="application/json",
                              body=json.dumps(data))

            def _stale_review(route):
                route.fulfill(status=200, content_type="application/json",
                              body=json.dumps({"ok": True,
                                               "review": _STALE_REVIEW}))

            page.route("**/api/state**", _strip_review)
            page.route("**/api/review", _stale_review)
            page.goto(f"http://127.0.0.1:{gui.port}/",
                      wait_until="domcontentloaded", timeout=15000)
            page.wait_for_function(
                "() => window.PDC && window.PDC.S && window.PDC.S.statusLoaded === true",
                timeout=10000)
            page.wait_for_function(
                "() => window.PDC.S.review && window.PDC.S.review.id === 'rev-stale'",
                timeout=10000)

            # Collapse the diff so the diff-pill branch renders with S.review
            # present but the fresh status snapshot's s.review missing.
            page.evaluate("""() => {
                window.PDC.S.ui.diffOpen = false;
                window.PDC.refreshState();
            }""")
            page.wait_for_timeout(300)
            assert errors == [], errors
            page.wait_for_selector("#diffPill", state="visible", timeout=5000)
            pill_text = page.locator("#diffPill").inner_text()
            assert "Review" in pill_text, pill_text
        finally:
            browser.close()
