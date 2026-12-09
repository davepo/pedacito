"""v0.8.3 regression: re-clicking a theme name must not drop High Contrast.

When WCAG AAA high contrast is enabled (``gui_high_contrast`` in config, the
shared ``themes.json`` flag, ``data-high-contrast="true"`` on <html>), clicking
a CSS scheme pill (``selectCssScheme``) or an engine theme pill
(``selectTheme``) -- including re-clicking the SAME name -- must keep the
high-contrast overlay applied. The old ``selectCssScheme`` called
``applyTheme``, which wipes the inline high-contrast tokens via
``clearThemeTokens`` and never re-applied them, so the page stayed
``data-high-contrast="true"`` (checkbox checked) while silently painting the
non-contrast palette.

Text pins run everywhere; the live checks drive the real GUI in headless
Chromium and are skipped when Playwright is absent.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from pedacito import domcheck, themes  # noqa: E402
from pedacito.gui import server  # noqa: E402
from test_gui import gui as _shared_gui  # noqa: F401  (pytest re-export)

STATIC = Path(server.__file__).resolve().parent / "static"


@pytest.fixture
def gui(_shared_gui):  # noqa: F811  (re-export the fixture imported above)
    return _shared_gui


# --------------------------------------------------------------- text pins ----

def test_select_css_scheme_reapplies_high_contrast():
    app = (STATIC / "app.js").read_text(encoding="utf-8")
    body = app.split("function selectCssScheme(name) {", 1)[1]
    body = body.split("\n  }\n", 1)[0]
    assert "applyTheme(name, true);" in body
    # The fix: when the high-contrast overlay is active, re-apply it.
    assert "data-high-contrast" in body
    assert "loadActiveTheme();" in body


# ------------------------------------------------------- live browser pins ----

requires_pw = pytest.mark.skipif(
    not domcheck.available()[0], reason="Playwright + Chromium not installed")


def _launch(gui):
    from playwright.sync_api import sync_playwright
    try:
        pw = sync_playwright().start()
        chromium = pw.chromium.launch(headless=True)
    except Exception as e:                       # pragma: no cover - env
        pytest.skip(f"Chromium is unavailable: {e}")
    pg = chromium.new_page()
    errors = []
    pg.on("pageerror", lambda e: errors.append(str(e)))
    pg.goto(f"http://127.0.0.1:{gui.port}/")
    return pg, errors, chromium, pw


def _wait_scheme(pg, name):
    pg.wait_for_function(
        "(n) => localStorage.getItem('pedacito_theme') === n",
        arg=name, timeout=15000)


def _wait_inline_bg(pg, value):
    """Wait until the inline ``--bg`` (the high-contrast overlay) equals `value`.

    A CSS-native scheme paints its crafted palette via ``data-theme`` with no
    inline tokens; the high-contrast overlay is what puts ``--bg`` inline. When
    the overlay is dropped, ``--bg`` reads as the empty string and this times
    out."""
    pg.wait_for_function(
        "(v) => document.documentElement.style.getPropertyValue('--bg') === v",
        arg=value, timeout=15000)


_NORD = {
    "bg": "#181825", "surface": "#181825", "surface_alt": "#313244",
    "text": "#cdd6f4", "muted": "#a6adc8", "accent": "#89b4fa",
    "border": "#45475a", "success": "#a6e3a1", "warning": "#fab387",
    "danger": "#f38ba8",
}
_TOKYO = {
    "bg": "#1a1b26", "surface": "#16161e", "surface_alt": "#24283b",
    "text": "#c0caf5", "muted": "#565f89", "accent": "#7aa2f7",
    "border": "#292e42", "success": "#9ece6a", "warning": "#e0af68",
    "danger": "#f7768e",
}


@requires_pw
def test_high_contrast_survives_reclicking_a_css_scheme(
        gui, tmp_path, monkeypatch):
    monkeypatch.setattr(themes, "THEMES_FILE", tmp_path / "cfg" / "themes.json")
    status, body = gui.post("/api/themes/high-contrast", {"on": True})
    assert status == 200 and body["high_contrast"] is True

    nord_hc = themes.to_high_contrast(_NORD)
    pg, errors, chromium, pw = _launch(gui)
    try:
        pg.click("#themeBtn")
        pg.wait_for_selector('.theme-pill[title="nord"]', timeout=10000)
        assert pg.is_checked("#themeHighContrast") is True

        # First pick paints the crafted scheme with the AAA overlay on top.
        pg.click('.theme-pill[title="nord"]')
        _wait_scheme(pg, "nord")
        _wait_inline_bg(pg, nord_hc["bg"])
        assert pg.evaluate(
            "() => document.documentElement.getAttribute('data-high-contrast')"
        ) == "true"

        # Re-clicking the SAME scheme must keep high contrast (this is the bug).
        pg.click('.theme-pill[title="nord"]')
        _wait_inline_bg(pg, nord_hc["bg"])
        assert pg.evaluate(
            "() => document.documentElement.getAttribute('data-high-contrast')"
        ) == "true"
        assert pg.is_checked("#themeHighContrast") is True
        assert not errors, errors
    finally:
        chromium.close()
        pw.stop()


@requires_pw
def test_high_contrast_survives_reclicking_an_engine_theme(
        gui, tmp_path, monkeypatch):
    monkeypatch.setattr(themes, "THEMES_FILE", tmp_path / "cfg" / "themes.json")
    status, body = gui.post("/api/themes/high-contrast", {"on": True})
    assert status == 200 and body["high_contrast"] is True
    status, body = gui.post("/api/themes/save", {
        "name": "tokyo-custom", "tokens": _TOKYO})
    assert status == 200 and body["ok"]

    tokyo_hc = themes.to_high_contrast(_TOKYO)
    pg, errors, chromium, pw = _launch(gui)
    try:
        pg.click("#themeBtn")
        pg.wait_for_selector('.theme-pill[title="tokyo-custom"]', timeout=10000)
        assert pg.is_checked("#themeHighContrast") is True

        pg.click('.theme-pill[title="tokyo-custom"]')
        _wait_scheme(pg, "tokyo-custom")
        _wait_inline_bg(pg, tokyo_hc["bg"])
        assert pg.evaluate(
            "() => document.documentElement.getAttribute('data-high-contrast')"
        ) == "true"

        # Re-clicking the SAME engine palette must keep high contrast too.
        pg.click('.theme-pill[title="tokyo-custom"]')
        _wait_inline_bg(pg, tokyo_hc["bg"])
        assert pg.evaluate(
            "() => document.documentElement.getAttribute('data-high-contrast')"
        ) == "true"
        assert pg.is_checked("#themeHighContrast") is True
        assert not errors, errors
    finally:
        chromium.close()
        pw.stop()
