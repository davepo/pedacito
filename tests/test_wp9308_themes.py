"""WP-9308: Theme palette separation, WCAG relative luminance contrast,
all 11 preset corrections, Theme Manager live preview/validation, and
CSS / engine / first-paint parity.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from pedacito import config as config_mod  # noqa: E402
from pedacito import domcheck, themes  # noqa: E402
from test_gui import gui as _shared_gui  # noqa: F401, E402

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "pedacito" / "gui" / "static"
LOCALES = ROOT / "pedacito" / "locales"
CODES = ("en", "es", "fr", "de", "pt-br", "ja", "zh")

EXPECTED_PRESETS = (
    "slate", "light", "daylight", "nord", "midnight",
    "jazz_solo", "trapper_keeper", "memphis_arcade", "windbreaker",
    "high_contrast_dark", "high_contrast_light",
)


@pytest.fixture
def gui(_shared_gui):  # noqa: F811
    return _shared_gui


def _parse_css_theme_blocks() -> dict[str, dict[str, str]]:
    css = (STATIC / "styles" / "themes.css").read_text(encoding="utf-8")
    blocks: dict[str, dict[str, str]] = {}
    for match in re.finditer(
        r'(?::root,\s*)?html\[data-theme="([^"]+)"\]\s*\{([^}]+)\}', css
    ):
        name = match.group(1)
        props = dict(re.findall(r"(--[a-z0-9-]+)\s*:\s*([^;]+);", match.group(2)))
        blocks.setdefault(name, {}).update(props)
    return blocks


def _node() -> str | None:
    return shutil.which("node")


def _run_themes_js(expr: str) -> str:
    node = _node()
    assert node is not None, "node is required for JS parity tests"
    src = (STATIC / "views" / "themes.js").read_text(encoding="utf-8")
    # Strip the ESM import line and export block so pure functions run under CJS/vm
    pure = re.sub(r"^import\s+\{[^}]+\}\s+from\s+'../app\.js';\s*", "", src, flags=re.M)
    pure = re.sub(r"\nexport\s+\{[\s\S]*?\};\s*$", "\n", pure)
    script = (
        "const $ = () => null;\n"
        "const PDC = { t: (k, v, fb) => fb };\n"
        "const clear = () => {};\n"
        "const h = () => ({});\n"
        "const document = { documentElement: { style: { setProperty(){}, removeProperty(){} }, dataset: {}, getAttribute(){ return null; }, removeAttribute(){}, setAttribute(){} } };\n"
        + pure
        + "\nconsole.log(JSON.stringify((" + expr + ")));\n"
    )
    # The full palette script exceeds the Windows command-line length limit.
    proc = subprocess.run([node, "-"], input=script, capture_output=True,
                          text=True, encoding="utf-8", timeout=30)
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip()


# ------------------------------------------------------- schema & presets ----

def test_ten_serialized_keys_and_eleven_preset_ids():
    assert len(themes.THEME_KEYS) == 10
    assert tuple(themes.BUILTIN_THEMES) == EXPECTED_PRESETS
    assert tuple(config_mod._ENUM_FIELDS["gui_theme"]) == EXPECTED_PRESETS


@pytest.mark.parametrize("name", EXPECTED_PRESETS)
def test_unrounded_wcag_contrast_across_all_interaction_states(name):
    tokens = themes.BUILTIN_THEMES[name]
    hc = name in ("high_contrast_dark", "high_contrast_light")
    results = themes.audit_theme_contrast(tokens, high_contrast=hc)
    failures = [r for r in results if not r["ok"]]
    assert not failures, (name, failures)

    # AAA transform of every preset must pass >=7.0 text and >=3.0 indicators
    aaa_tokens = themes.to_high_contrast(tokens)
    aaa_results = themes.audit_theme_contrast(aaa_tokens, high_contrast=True)
    aaa_failures = [r for r in aaa_results if not r["ok"]]
    assert not aaa_failures, (name + " AAA", aaa_failures)

    # Distinct cyan, rep, line2, and ANSI 4/5/6
    props = themes.theme_css_properties(tokens, high_contrast=hc)
    assert props["--cyan"] != props["--rep"]
    assert props["--line2"] != props["--border"]
    assert len({props["--ansi-4"], props["--ansi-5"], props["--ansi-6"]}) == 3


def test_preset_specific_corrections():
    # Slate: dark ink on bright danger fill >= 4.5:1 default & hovered
    slate = themes.theme_css_properties(themes.BUILTIN_THEMES["slate"])
    assert themes.relative_luminance(slate["--danger-fg"]) < 0.05
    assert themes.contrast_ratio(slate["--danger-fg"], slate["--danger"]) >= 4.5
    assert themes.contrast_ratio(slate["--danger-fg"], slate["--danger-hover"]) >= 4.5

    # Light: clear control boundary >= 3.0:1, deepened primary hover >= 4.5:1
    light = themes.theme_css_properties(themes.BUILTIN_THEMES["light"])
    assert themes.contrast_ratio(light["--control-border"], light["--surface"]) >= 3.0
    assert themes.contrast_ratio(light["--control-border"], light["--bg"]) >= 3.0
    assert themes.relative_luminance(light["--accent-hover"]) < themes.relative_luminance(light["--accent"])
    assert themes.contrast_ratio(light["--accent-fg"], light["--accent-hover"]) >= 4.5

    # Daylight: darkened primary hover & active pill hover >= 4.5:1; no stark white secondary button
    daylight = themes.theme_css_properties(themes.BUILTIN_THEMES["daylight"])
    assert daylight["--btn-bg"] != "#ffffff"
    assert themes.relative_luminance(daylight["--accent-hover"]) < themes.relative_luminance(daylight["--accent"])
    assert themes.contrast_ratio(daylight["--accent-fg"], daylight["--accent-hover"]) >= 4.5
    assert themes.contrast_ratio(daylight["--selected-fg"], daylight["--selected-bg"]) >= 4.5

    # Nord: Polar Night, Snow Storm, Frost, Aurora + prior palette helper
    nord = themes.BUILTIN_THEMES["nord"]
    assert nord["bg"] == "#242933"
    assert nord["surface"] == "#2e3440"
    assert nord["accent"] == "#88c0d0"
    assert nord["success"] == "#a3be8c"
    assert nord["warning"] == "#ebcb8b"
    prior = themes.get_importable_preset("catppuccin-mocha")
    assert prior["bg"] == "#181825" and prior["accent"] == "#89b4fa"
    assert "catppuccin-mocha" not in themes.BUILTIN_THEMES

    # Midnight: dark ink on rose danger >= 4.5:1 default & hovered + distinct picker label
    midnight = themes.theme_css_properties(themes.BUILTIN_THEMES["midnight"])
    assert themes.relative_luminance(midnight["--danger-fg"]) < 0.05
    assert themes.contrast_ratio(midnight["--danger-fg"], midnight["--danger"]) >= 4.5
    assert themes.contrast_ratio(midnight["--danger-fg"], midnight["--danger-hover"]) >= 4.5
    app_js = (STATIC / "app.js").read_text(encoding="utf-8")
    midnight_line = next(ln for ln in app_js.splitlines() if "midnight:" in ln)
    assert "high contrast" not in midnight_line.lower()

    # Jazz Cup: #00695c functional teal, #147537 success, drop pink fade #d81b60
    jazz = themes.BUILTIN_THEMES["jazz_solo"]
    assert jazz["accent"] == "#00695c"
    assert jazz["success"] == "#147537"
    themes_css = (STATIC / "styles" / "themes.css").read_text(encoding="utf-8")
    assert "#d81b60" not in themes_css

    # Trapper Keeper: #087336 success
    assert themes.BUILTIN_THEMES["trapper_keeper"]["success"] == "#087336"

    # Memphis Arcade: #ff5299 danger + retuned hover with dark ink
    memphis = themes.theme_css_properties(themes.BUILTIN_THEMES["memphis_arcade"])
    assert memphis["--danger"] == "#ff5299"
    assert memphis["--danger-fg"] == "#121324"
    assert themes.contrast_ratio(memphis["--danger-fg"], memphis["--danger-hover"]) >= 4.5

    # Windbreaker: #ff6262 danger
    assert themes.BUILTIN_THEMES["windbreaker"]["danger"] == "#ff6262"


# ----------------------------------------------- CSS / engine / JS parity ----

def test_css_blocks_match_engine_tokens_and_interaction_roles():
    blocks = _parse_css_theme_blocks()
    assert set(blocks) == set(EXPECTED_PRESETS)
    role_keys = (
        "--bg", "--text", "--muted", "--accent", "--accent-fg", "--accent-hover",
        "--accent-active", "--accent-text", "--accent-soft", "--selected-bg",
        "--selected-fg", "--hover-bg", "--active-bg", "--danger-fg",
        "--danger-hover", "--danger-active", "--danger-text", "--success-text",
        "--warning-text", "--focus-ring", "--control-border", "--line2",
        "--divider", "--btn-bg", "--btn-hover", "--btn-active", "--btn-border",
        "--add-bg", "--del-bg",
    )
    for name in EXPECTED_PRESETS:
        tokens = themes.BUILTIN_THEMES[name]
        hc = name in ("high_contrast_dark", "high_contrast_light")
        eng = themes.theme_css_properties(tokens, high_contrast=hc)
        css_block = blocks[name]
        for key in role_keys:
            assert css_block.get(key) == eng[key], (name, key, css_block.get(key), eng[key])
        # Distinct ANSI 4/5/6 in crafted CSS too
        assert len({css_block["--ansi-4"], css_block["--ansi-5"], css_block["--ansi-6"]}) == 3


@pytest.mark.skipif(_node() is None, reason="node is required for JS parity tests")
def test_js_theme_engine_matches_python_engine_exactly():
    samples = list(themes.BUILTIN_THEMES.values()) + [
        {
            "bg": "#1e1e2e", "surface": "#181825", "surface_alt": "#313244",
            "text": "#cdd6f4", "muted": "#a6adc8", "accent": "#cba6f7",
            "border": "#45475a", "success": "#a6e3a1", "warning": "#fab387",
            "danger": "#f38ba8",
        },
        {
            "bg": "#fdf6e3", "surface": "#eee8d5", "surface_alt": "#e4ddc8",
            "text": "#073642", "muted": "#586e75", "accent": "#268bd2",
            "border": "#93a1a1", "success": "#859900", "warning": "#b58900",
            "danger": "#dc322f",
        },
    ]
    js_out = json.loads(_run_themes_js(
        f"{json.dumps(samples)}.map((t) => ({{ normal: themeCssProperties(t, false), hc: themeCssProperties(t, true) }}))"
    ))
    for idx, sample in enumerate(samples):
        assert js_out[idx]["normal"] == themes.theme_css_properties(sample, high_contrast=False)
        assert js_out[idx]["hc"] == themes.theme_css_properties(sample, high_contrast=True)

    # WCAG relative luminance themeContrast (replaces old weighted-byte threshold)
    slate_dng_fg = json.loads(_run_themes_js("themeContrast('#f85149', '#0d1117', '#ffffff')"))
    assert slate_dng_fg == "#0d1117"
    mid_dng_fg = json.loads(_run_themes_js("themeContrast('#fb7185', '#05070a', '#ffffff')"))
    assert mid_dng_fg == "#05070a"


@pytest.mark.skipif(_node() is None, reason="node is required for JS parity tests")
def test_js_to_high_contrast_matches_python_for_all_presets():
    samples = [themes.BUILTIN_THEMES[name] for name in EXPECTED_PRESETS]
    js_out = json.loads(_run_themes_js(
        f"{json.dumps(samples)}.map((t) => toHighContrast(t))"
    ))
    for name, js_tokens in zip(EXPECTED_PRESETS, js_out):
        assert js_tokens == themes.to_high_contrast(themes.BUILTIN_THEMES[name]), name


@pytest.mark.skipif(_node() is None, reason="node is required for JS parity tests")
def test_js_audit_theme_draft_passes_all_presets_off_and_on():
    samples = [themes.BUILTIN_THEMES[name] for name in EXPECTED_PRESETS]
    js_out = json.loads(_run_themes_js(
        f"{json.dumps(samples)}.map((t) => ["
        "auditThemeDraft(t, false).filter((r) => !r.ok),"
        "auditThemeDraft(t, true).filter((r) => !r.ok)])"
    ))
    for name, (off_failures, on_failures) in zip(EXPECTED_PRESETS, js_out):
        assert off_failures == [], (name, "HC off", off_failures)
        assert on_failures == [], (name, "HC on", on_failures)


@pytest.mark.skipif(_node() is None, reason="node is required for JS parity tests")
def test_js_audit_theme_draft_still_flags_broken_custom_palette_with_hc_off():
    broken = {
        "bg": "#808080", "surface": "#808080", "surface_alt": "#808080",
        "text": "#777777", "muted": "#777777", "accent": "#777777",
        "border": "#777777", "success": "#777777", "warning": "#777777",
        "danger": "#777777",
    }
    failures = json.loads(_run_themes_js(
        f"auditThemeDraft({json.dumps(broken)}, false).filter((r) => !r.ok)"
    ))
    assert failures, "auditor must not weaken when high contrast is off"
    assert any(f["pair"] == "text on bg" for f in failures), failures


@pytest.mark.skipif(_node() is None, reason="node is required for JS parity tests")
def test_js_hc_derived_button_pairs_meet_aaa_unrounded():
    samples = [themes.BUILTIN_THEMES[name] for name in EXPECTED_PRESETS]
    js_css = json.loads(_run_themes_js(
        f"{json.dumps(samples)}.map((t) => themeCssProperties(toHighContrast(t), true))"
    ))
    pairs = (
        ("--accent-fg", "--accent"),
        ("--accent-fg", "--accent-hover"),
        ("--danger-fg", "--danger"),
        ("--danger-fg", "--danger-hover"),
    )
    for name, props in zip(EXPECTED_PRESETS, js_css):
        for fg_key, bg_key in pairs:
            ratio = themes.contrast_ratio(props[fg_key], props[bg_key])
            assert ratio >= 7.0, (name, fg_key, bg_key, props[fg_key], props[bg_key], ratio)


def test_first_paint_theme_js_uses_wcag_luminance_and_aaa_rules_suppress_decor():
    theme_js = (STATIC / "theme.js").read_text(encoding="utf-8")
    assert "0.03928" in theme_js and "12.92" in theme_js and "2.4" in theme_js
    assert "0.179" in theme_js
    app_css = (STATIC / "app.css").read_text(encoding="utf-8")
    assert "border-image: none !important" in app_css
    assert "background-image: none !important" in app_css
    assert "box-shadow: none !important" in app_css
    themes_css = (STATIC / "styles" / "themes.css").read_text(encoding="utf-8")
    for retro in ("jazz_solo", "memphis_arcade", "trapper_keeper", "windbreaker"):
        assert f'html[data-theme="{retro}"]:not([data-high-contrast="true"]) #topbar' in themes_css


def test_all_seven_locales_carry_new_theme_keys():
    en = json.loads((LOCALES / "en.json").read_text(encoding="utf-8"))
    new_keys = [k for k in en if k.startswith("gui.theme.")]
    assert len(new_keys) >= 24
    ph_re = re.compile(r"\{([^{}]+)\}")
    for code in CODES:
        cat = json.loads((LOCALES / f"{code}.json").read_text(encoding="utf-8"))
        for key in new_keys:
            assert key in cat and str(cat[key]).strip(), (code, key)
            assert sorted(ph_re.findall(en[key])) == sorted(ph_re.findall(cat[key])), (code, key)


# ------------------------------------------------------- live browser E2E ----

requires_pw = pytest.mark.skipif(
    not domcheck.available()[0], reason="Playwright + Chromium not installed"
)


def _launch(gui):
    from playwright.sync_api import sync_playwright
    try:
        pw = sync_playwright().start()
        chromium = pw.chromium.launch(headless=True)
    except Exception as e:  # pragma: no cover
        pytest.skip(f"Chromium unavailable: {e}")
    pg = chromium.new_page()
    errors = []
    pg.on("pageerror", lambda e: errors.append(str(e)))
    pg.goto(f"http://127.0.0.1:{gui.port}/", wait_until="networkidle")
    return pg, errors, chromium, pw


@requires_pw
def test_browser_draft_rollback_custom_roundtrip_and_retro_hc_transition(
    gui, tmp_path, monkeypatch
):
    monkeypatch.setattr(themes, "THEMES_FILE", tmp_path / "cfg" / "themes.json")
    assert gui.post("/api/settings/theme", {"gui_theme": "jazz_solo"})[0] == 200
    pg, errors, chromium, pw = _launch(gui)
    try:
        pg.wait_for_function("() => localStorage.getItem('pedacito_theme') === 'jazz_solo'", timeout=15000)
        initial_topbar_bg_img = pg.evaluate(
            "() => getComputedStyle(document.getElementById('topbar')).backgroundImage"
        )
        assert "svg+xml" in initial_topbar_bg_img

        # 1. Open Theme Manager, preview a poor-contrast draft -> live sample + validation appear,
        #    first-paint cache stays untouched, and Escape rolls back colors & motif.
        pg.click("#themeBtn")
        pg.wait_for_selector("#themePreview", state="visible", timeout=10000)
        pg.wait_for_selector("#themeValidation", state="visible", timeout=10000)
        pg.fill("#themeImport", json.dumps({
            "name": "bad-draft",
            "tokens": {
                "bg": "#222222", "surface": "#252525", "surface_alt": "#282828",
                "text": "#444444", "muted": "#333333", "accent": "#2a2a2a",
                "border": "#292929", "success": "#334433", "warning": "#444422",
                "danger": "#442222",
            },
        }))
        pg.click("#themeImportBtn")
        pg.wait_for_selector("#themeValList .theme-val-item", timeout=5000)
        assert "failing" in pg.text_content("#themeValBadge").lower()
        # Live preview changed root inline --bg, but did NOT write localStorage cache
        assert pg.evaluate("() => document.documentElement.style.getPropertyValue('--bg')") == "#222222"
        assert pg.evaluate("() => localStorage.getItem('pedacito_theme_css')") is None
        assert pg.evaluate("() => localStorage.getItem('pedacito_theme')") == "jazz_solo"

        # Escape restores jazz_solo colors & SVG motif
        pg.keyboard.press("Escape")
        pg.wait_for_selector(".overlay", state="detached", timeout=5000)
        assert pg.evaluate("() => document.documentElement.getAttribute('data-theme')") == "jazz_solo"
        assert pg.evaluate("() => document.documentElement.style.getPropertyValue('--bg')") == ""
        assert "svg+xml" in pg.evaluate(
            "() => getComputedStyle(document.getElementById('topbar')).backgroundImage"
        )

        # 2. Failed save (empty name or built-in name) restores prior colors & motif
        pg.click("#themeBtn")
        pg.wait_for_selector("#themeImport", state="visible", timeout=10000)
        pg.fill("#themeImport", json.dumps({
            "name": "nord",
            "tokens": dict(themes.BUILTIN_THEMES["memphis_arcade"]),
        }))
        pg.click("#themeImportBtn")
        assert pg.evaluate("() => document.documentElement.style.getPropertyValue('--bg')") == "#121324"
        pg.click("#themeSave")
        pg.wait_for_function(
            "() => (document.getElementById('themeStatus').textContent || '').toLowerCase().includes('built-in')",
            timeout=5000,
        )
        assert pg.evaluate("() => document.documentElement.getAttribute('data-theme')") == "jazz_solo"
        assert pg.evaluate("() => document.documentElement.style.getPropertyValue('--bg')") == ""

        # 3. Cancel button also restores prior draft cleanly
        pg.fill("#themeImport", json.dumps({
            "name": "custom-dark",
            "tokens": {
                "bg": "#101418", "surface": "#181e24", "surface_alt": "#222a33",
                "text": "#f0f4f8", "muted": "#a6b3c2", "accent": "#4da6ff",
                "border": "#3c4856", "success": "#4ade80", "warning": "#fbbf24",
                "danger": "#ff6b6b",
            },
        }))
        pg.click("#themeImportBtn")
        assert pg.evaluate("() => document.documentElement.style.getPropertyValue('--bg')") == "#101418"
        pg.click(".modal-foot button:has-text('Cancel')")
        pg.wait_for_selector(".overlay", state="detached", timeout=5000)
        assert pg.evaluate("() => document.documentElement.getAttribute('data-theme')") == "jazz_solo"
        assert pg.evaluate("() => document.documentElement.style.getPropertyValue('--bg')") == ""

        # 4. Retro -> Custom Dark -> High Contrast -> Original Retro transition + reload round-trip
        pg.click("#themeBtn")
        pg.wait_for_selector("#themeImport", state="visible", timeout=10000)
        pg.fill("#themeImport", json.dumps({
            "name": "custom-dark",
            "tokens": {
                "bg": "#101418", "surface": "#181e24", "surface_alt": "#222a33",
                "text": "#f0f4f8", "muted": "#a6b3c2", "accent": "#4da6ff",
                "border": "#3c4856", "success": "#4ade80", "warning": "#fbbf24",
                "danger": "#ff6b6b",
            },
        }))
        pg.click("#themeImportBtn")
        pg.click("#themeSave")
        pg.wait_for_function("() => localStorage.getItem('pedacito_theme') === 'custom-dark'", timeout=10000)
        pg.reload(wait_until="networkidle")
        pg.wait_for_function("() => localStorage.getItem('pedacito_theme') === 'custom-dark'", timeout=15000)
        assert pg.evaluate("() => getComputedStyle(document.documentElement).getPropertyValue('--bg').trim()") == "#101418"
        assert pg.evaluate("() => getComputedStyle(document.documentElement).getPropertyValue('--ansi-4').trim()") != pg.evaluate("() => getComputedStyle(document.documentElement).getPropertyValue('--ansi-5').trim()")

        # High contrast ON -> suppresses bg image / border-image & enforces AAA
        pg.click("#themeBtn")
        pg.wait_for_selector("#themeHighContrast", state="visible", timeout=10000)
        pg.click("#themeHighContrast")
        pg.wait_for_function("() => document.documentElement.getAttribute('data-high-contrast') === 'true'", timeout=10000)
        assert pg.evaluate("() => getComputedStyle(document.getElementById('topbar')).backgroundImage") == "none"

        # Back to original retro + turn off High Contrast -> all derived inline overrides cleared & motif restored
        pg.click("#themeHighContrast")
        pg.wait_for_function("() => !document.documentElement.hasAttribute('data-high-contrast')", timeout=10000)
        pg.click('.theme-pill[title="jazz_solo"]')
        pg.wait_for_function("() => localStorage.getItem('pedacito_theme') === 'jazz_solo'", timeout=10000)
        assert pg.evaluate("() => document.documentElement.getAttribute('data-theme')") == "jazz_solo"
        assert pg.evaluate("() => document.documentElement.style.getPropertyValue('--bg')") == ""
        assert pg.evaluate("() => document.documentElement.style.getPropertyValue('--accent-fg')") == ""
        assert "svg+xml" in pg.evaluate(
            "() => getComputedStyle(document.getElementById('topbar')).backgroundImage"
        )

        # Custom Light round-trip too
        pg.fill("#themeImport", json.dumps({
            "name": "custom-light",
            "tokens": {
                "bg": "#f7f9fc", "surface": "#ffffff", "surface_alt": "#edf2f7",
                "text": "#1a202c", "muted": "#4a5568", "accent": "#1d4ed8",
                "border": "#cbd5e0", "success": "#15803d", "warning": "#92400e",
                "danger": "#b91c1c",
            },
        }))
        pg.click("#themeImportBtn")
        pg.click("#themeSave")
        pg.wait_for_function("() => localStorage.getItem('pedacito_theme') === 'custom-light'", timeout=10000)
        assert pg.evaluate("() => document.documentElement.dataset.scheme") == "light"
        assert not errors, errors
    finally:
        chromium.close()
        pw.stop()
