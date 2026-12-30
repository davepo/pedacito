"""WP-9022a: Behavior-preserving pure static ES-module & CSS modularization tests.

Verifies:
- Line-count reductions on app.js (< 3500), settings.js (< 1800), app.css (< 1000).
- New static ES view modules under pedacito/gui/static/views/ (themes.js,
  dialogs.js, workspace.js, settings_providers.js, settings_mcp.js) with zero
  build tools, zero CDN URLs, zero innerHTML, zero window.PDC, and resolvable
  exports/imports.
- New static CSS stylesheets under pedacito/gui/static/styles/ (themes.css,
  workspace.css, components.css) imported cleanly at the top of app.css.
- Offline service worker sw.js retains CACHE = 'pedacito-shell-v2' and precaches
  every /views/*.js and /styles/*.css asset in SHELL.
- Live HTTP serving + Playwright Chromium smoke test across Theme Manager,
  Settings tabs, Project dialogs, and Workspace tabs with zero page/console errors.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from pedacito import config as config_mod  # noqa: E402
from pedacito import domcheck  # noqa: E402

# ruff: noqa: F811
from test_gui import gui  # noqa: F401, E402

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "pedacito" / "gui" / "static"
VIEWS = STATIC / "views"
STYLES = STATIC / "styles"

NEW_VIEWS = (
    "themes.js",
    "dialogs.js",
    "workspace.js",
    "settings_providers.js",
    "settings_mcp.js",
)
NEW_STYLES = ("themes.css", "workspace.css", "components.css")

_HAS_PW = domcheck.available()[0]
requires_pw = pytest.mark.skipif(
    not _HAS_PW, reason="Playwright + Chromium not installed"
)


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _app_exports() -> set[str]:
    src = _read(STATIC / "app.js")
    block = src[src.rindex("\nexport {") + len("\nexport {"):]
    block = block[:block.index("};")]
    return {name.strip() for name in block.split(",") if name.strip()}


def _imports(src: str, module: str) -> set[str]:
    names: set[str] = set()
    pattern = r"import\s*\{([^}]*)\}\s*from\s*'" + re.escape(module) + "'"
    for match in re.finditer(pattern, src):
        names.update(n.strip() for n in match.group(1).split(",") if n.strip())
    return names


def test_line_count_reductions_meet_targets():
    app_lines = len(_read(STATIC / "app.js").splitlines())
    settings_lines = len(_read(STATIC / "settings.js").splitlines())
    css_lines = len(_read(STATIC / "app.css").splitlines())
    assert app_lines < 3500, f"app.js too large: {app_lines} LOC"
    assert settings_lines < 1800, f"settings.js too large: {settings_lines} LOC"
    assert css_lines < 1000, f"app.css too large: {css_lines} LOC"


def test_new_view_modules_exist_and_follow_static_esm_contract():
    exports = _app_exports()
    cdn_patterns = (
        r"""(?:src|href)\s*=\s*['"]https?://""",
        r"""\bfrom\s+['"]https?://""",
        r"""import\(\s*['"]https?://""",
        r"""https?://(?:cdn\.|unpkg\.com|cdnjs\.|jsdelivr\.net|esm\.sh|"""
        r"""fonts\.googleapis|fonts\.gstatic)""",
    )
    for name in NEW_VIEWS:
        path = VIEWS / name
        assert path.is_file(), name
        src = _read(path)
        assert src.strip(), name
        assert "require(" not in src, name
        assert "node_modules" not in src, name
        assert "window.PDC" not in src, name
        assert "innerHTML" not in src, name
        for pat in cdn_patterns:
            assert not re.search(pat, src), (name, pat)
        for sym in _imports(src, "../app.js"):
            assert sym in exports, f"{name} imports {sym} not exported by app.js"
        for spec in re.findall(r"from\s+'(\.{1,2}/[^']+)'", src):
            target = (path.parent / spec).resolve()
            assert target.is_file() and target.stat().st_size > 0, (name, spec)


def test_styles_modularized_and_imported_cleanly_at_top_of_app_css():
    app_css = _read(STATIC / "app.css")
    imports = re.findall(r"@import\s+url\(['\"](\./styles/[^'\"]+)['\"]\);", app_css)
    assert set(imports) == {f"./styles/{s}" for s in NEW_STYLES}
    # All @import rules must precede the first CSS rule block
    first_rule = app_css.index("* { box-sizing: border-box; }")
    last_import = max(app_css.index(f"./styles/{s}") for s in NEW_STYLES)
    assert last_import < first_rule

    for name in NEW_STYLES:
        path = STYLES / name
        assert path.is_file(), name
        src = _read(path)
        assert src.strip(), name
        assert not re.search(r"https?://|//cdn\.|fonts\.googleapis", src), name

    themes_css = _read(STYLES / "themes.css")
    for scheme in config_mod._ENUM_FIELDS["gui_theme"]:
        assert f'html[data-theme="{scheme}"]' in themes_css, scheme


def test_sw_shell_precaches_all_views_and_styles_with_v2_cache():
    from pedacito import __version__

    sw = _read(STATIC / "sw.js")
    assert f"const PED_VERSION = '{__version__}';" in sw
    assert "const CACHE_PREFIX = 'pedacito-shell-';" in sw
    assert "const CACHE = `${CACHE_PREFIX}${PED_VERSION}`;" in sw
    shell = re.search(r"const SHELL = \[(.*?)\];", sw, flags=re.S)
    assert shell, "SHELL array not found"
    entries = set(re.findall(r"'([^']+)'", shell.group(1)))
    for path in sorted(VIEWS.glob("*.js")):
        assert f"/views/{path.name}" in entries, path.name
    for path in sorted(STYLES.glob("*.css")):
        assert f"/styles/{path.name}" in entries, path.name


def test_http_server_serves_new_views_and_styles(gui):
    for n in NEW_VIEWS:
        status, hdrs, body = gui.req("GET", f"/views/{n}")
        assert status == 200, (n, status)
        lower = {k.lower(): v for k, v in hdrs.items()}
        assert "javascript" in lower.get("content-type", ""), lower
        assert len(body) > 50
    for s in NEW_STYLES:
        status, hdrs, body = gui.req("GET", f"/styles/{s}")
        assert status == 200, (s, status)
        lower = {k.lower(): v for k, v in hdrs.items()}
        assert "text/css" in lower.get("content-type", ""), lower
        assert len(body) > 50


@requires_pw
def test_modularized_gui_renders_themes_settings_dialogs_and_workspace_tabs(gui, tmp_path):
    from playwright.sync_api import sync_playwright

    # Seed user config and an open project so all Settings and Workspace tabs load cleanly.
    status, _ = gui.post("/api/settings/setup", {
        "base_url": "http://127.0.0.1:8080/v1",
        "model": "demo-model",
        "vram_gb": "8",
    })
    assert status == 200
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "app.py").write_text("print('ok')\n", encoding="utf-8")
    st_p, _ = gui.post("/api/project", {"path": str(proj), "profile": ""})
    assert st_p in (200, 202)
    gui.wait_idle()

    errors: list[str] = []
    base = f"http://127.0.0.1:{gui.port}/"
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 840})
            page.on("pageerror", lambda err: errors.append(f"pageerror: {err}"))
            page.on(
                "console",
                lambda msg: errors.append(f"console: {msg.text}")
                if msg.type == "error"
                else None,
            )
            page.goto(base, wait_until="networkidle", timeout=15000)
            page.wait_for_selector("#topbar", state="visible", timeout=15000)

            # Verify styles/themes.css variables took effect
            bg = page.evaluate(
                "() => getComputedStyle(document.documentElement).getPropertyValue('--bg').trim()"
            )
            assert bg == "#0d1117", bg

            # Open Theme Manager (views/themes.js)
            page.click("#themeBtn")
            page.wait_for_selector("#themeGrid .theme-pill", state="visible", timeout=10000)
            page.keyboard.press("Escape")
            page.wait_for_selector(".overlay", state="detached", timeout=5000)

            # Open Settings modal and click through every tab (settings.js + providers + mcp)
            page.click("#settingsBtn")
            page.wait_for_selector(".modal.settings-modal .stabs button", state="visible", timeout=10000)
            # WP-9900B Slice 2B: Settings opens on the Essential tab (2 tab
            # buttons); Show Advanced Settings reveals the full legacy bar.
            page.click("#settingsShowAdvanced")
            stab_count = page.locator(".modal.settings-modal .stabs button").count()
            assert stab_count == 10, stab_count
            for idx in range(stab_count):
                page.locator(".modal.settings-modal .stabs button").nth(idx).click()
                page.wait_for_timeout(80)
            page.keyboard.press("Escape")
            page.wait_for_selector(".overlay", state="detached", timeout=5000)

            # Open Memory dialog via Project menu (views/dialogs.js)
            page.click("#projMenuBtn")
            page.wait_for_selector(".dropdown .menuitem", state="visible", timeout=5000)
            page.evaluate(
                """() => {
                    const items = Array.from(document.querySelectorAll('.dropdown .menuitem'));
                    const btn = items.find((b) => /Memory & repo lessons/i.test(b.textContent || ''));
                    if (btn) btn.click();
                }"""
            )
            page.wait_for_selector(".modal", state="visible", timeout=5000)
            page.keyboard.press("Escape")
            page.wait_for_selector(".overlay", state="detached", timeout=5000)

            # Switch Workspace tabs (views/workspace.js)
            tab_count = page.locator("#wsTabs button").count()
            assert tab_count >= 5
            for idx in range(tab_count):
                page.locator("#wsTabs button").nth(idx).click()
                page.wait_for_timeout(120)
        finally:
            browser.close()
    assert errors == [], errors
