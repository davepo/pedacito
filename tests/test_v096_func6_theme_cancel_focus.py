"""FUNC-6 (R02 2A-0.9.3-115): Theme Cancel restores prior palette + focus."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from pedacito import domcheck, themes  # noqa: E402
from test_gui import gui as _shared_gui  # noqa: F401, E402


@pytest.fixture
def gui(_shared_gui):  # noqa: F811
    return _shared_gui


@pytest.mark.skipif(not domcheck.available()[0],
                    reason="Playwright + Chromium not installed")
def test_theme_preset_keeps_focus_and_cancel_restores_slate(
        gui, tmp_path, monkeypatch):
    from playwright.sync_api import sync_playwright

    monkeypatch.setattr(themes, "THEMES_FILE", tmp_path / "cfg" / "themes.json")
    status, body = gui.post("/api/settings/setup", {
        "base_url": "http://127.0.0.1:1/v1",
        "model": "test-model",
        "vram_gb": "8",
    })
    assert status == 200 and body.get("ok") is True, body
    assert gui.post("/api/settings/theme", {"gui_theme": "slate"})[0] == 200
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1180, "height": 820})
            page.add_init_script(
                "localStorage.setItem('pedacito_setup_shown','1');")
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
            page.click("#themeBtn")
            page.wait_for_selector("#themeGrid .theme-pill", timeout=10000)
            presets = [
                "slate", "light", "daylight", "nord", "midnight",
                "jazz_solo", "trapper_keeper", "memphis_arcade",
                "windbreaker", "high_contrast_dark", "high_contrast_light",
            ]
            for name in presets:
                page.click(f'#themeGrid .theme-pill[title="{name}"]')
                page.wait_for_function(
                    "(n) => { const a = document.activeElement;"
                    " return !!a && a.classList.contains('theme-pill')"
                    " && a.title === n; }",
                    arg=name, timeout=5000)
            page.click("#themeHighContrast")
            page.wait_for_function(
                "() => document.documentElement.getAttribute('data-high-contrast') === 'true'",
                timeout=5000)
            page.click("#themeHighContrast")
            page.wait_for_function(
                "() => document.documentElement.getAttribute('data-high-contrast') !== 'true'",
                timeout=5000)
            page.click(".modal-foot button:has-text('Cancel')")
            page.wait_for_selector(".overlay", state="detached", timeout=5000)
            page.click("#themeBtn")
            page.wait_for_selector("#themeGrid .theme-pill.on", timeout=10000)
            active = page.get_attribute("#themeGrid .theme-pill.on", "title")
            assert active == "slate", active
            assert page.evaluate(
                "() => localStorage.getItem('pedacito_theme')") == "slate"
            assert page.evaluate(
                "() => getComputedStyle(document.body).backgroundColor"
            ) == "rgb(13, 17, 23)"
            api = gui.get("/api/themes")[1]
            assert api["active_theme"] == "slate"
            assert api["gui_theme"] == "slate"
        finally:
            browser.close()
