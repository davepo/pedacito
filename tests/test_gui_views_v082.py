"""WP-8203a: the GUI's view modules under ``pedacito/gui/static/views/``.

The Preact/HTM entry point ``app.js`` hands the Help drawer, the Model
Benchmark dialog, the Security Notice banner and the Agents pop-out to native
ES modules. These tests pin the delivery contract: zero build step, zero Node,
zero CDN, every import resolvable on disk, the export surface app.js relies on,
and an offline service-worker shell that precaches every module it needs.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from pedacito import domcheck

# ruff: noqa: F811
from test_gui import gui  # noqa: F401  (pytest fixture: isolated live server)

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "pedacito" / "gui" / "static"
VIEWS = STATIC / "views"

APP_JS_LINES_BEFORE_WP8203A = 5173

# Each moved symbol and the module that now owns it.
MOVED = {
    "help.js": ["HelpDrawer", "HowPane"],
    "benchmarks.js": ["openBenchmarks"],
    "security.js": ["SecurityBanner"],
    "agents.js": ["PopoutAgents"],
    "permission.js": ["decidePermission", "syncPermissionModal"],
}

_HAS_PW = domcheck.available()[0]
requires_pw = pytest.mark.skipif(
    not _HAS_PW, reason="Playwright + Chromium not installed")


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


# ------------------------------------------------------- delivery and layout
def test_index_loads_only_the_entry_module_and_its_assets_exist():
    index = _read(STATIC / "index.html")
    scripts = re.findall(r'<script[^>]+src="([^"]+)"', index)
    assert '/static/app.js' in scripts
    assert '/static/theme.js' in scripts
    assert 'type="module" src="/static/app.js"' in index
    for src in scripts:
        target = STATIC / src.replace("/static/", "", 1)
        assert target.is_file(), src
        assert target.stat().st_size > 0, src


def test_every_static_import_resolves_to_a_non_empty_file_on_disk():
    sources = [STATIC / "app.js", STATIC / "settings.js", STATIC / "theme.js"]
    sources += sorted(VIEWS.glob("*.js"))
    checked = 0
    for path in sources:
        for spec in re.findall(r"from\s+'(\.{1,2}/[^']+)'", _read(path)):
            target = (path.parent / spec).resolve()
            assert target.is_file(), f"{path.name} imports missing {spec}"
            assert target.stat().st_size > 0, f"{path.name} imports empty {spec}"
            checked += 1
    assert checked >= 10


def test_each_view_module_is_native_esm_with_no_build_artifacts():
    modules = sorted(VIEWS.glob("*.js"))
    assert {p.name for p in modules} >= {
        "agents.js", "artifacts.js", "benchmarks.js", "chat.js", "help.js",
        "permission.js", "plan.js", "review.js", "security.js", "trace.js"}
    for path in modules:
        src = _read(path)
        assert src.strip(), path.name
        assert "require(" not in src, path.name
        assert "node_modules" not in src, path.name
        assert "window.PDC" not in src, path.name       # one PDC, from app.js
        assert not src.startswith("#!"), path.name


def test_no_build_tooling_or_node_dependencies_were_introduced():
    for forbidden in ("package.json", "package-lock.json", "node_modules",
                      "vite.config.js", "tsconfig.json"):
        assert not (STATIC / forbidden).exists(), forbidden
    assert not list(STATIC.rglob("*.ts")) and not list(STATIC.rglob("*.jsx"))
    assert not list(STATIC.rglob("*.map"))


def test_no_cdn_or_external_script_urls_in_gui_modules():
    patterns = [
        r"""(?:src|href)\s*=\s*['"]https?://""",
        r"""\bfrom\s+['"]https?://""",
        r"""import\(\s*['"]https?://""",
        r"""https?://(?:cdn\.|unpkg\.com|cdnjs\.|jsdelivr\.net|esm\.sh|"""
        r"""fonts\.googleapis|fonts\.gstatic)""",
    ]
    files = [STATIC / "app.js", STATIC / "settings.js", STATIC / "theme.js",
             STATIC / "sw.js", STATIC / "index.html"]
    files += sorted(VIEWS.glob("*.js"))
    for path in files:
        src = _read(path)
        for pat in patterns:
            assert not re.search(pat, src), (path.name, pat)


# ------------------------------------------------------------ module contract
def test_view_imports_name_only_what_app_js_actually_exports():
    exports = _app_exports()
    assert {"PDC", "S", "emit", "h", "$", "HOW_TOPICS", "askHow", "clearHow",
            "copyText", "helpClose", "openSetting", "openProject"} <= exports
    for path in sorted(VIEWS.glob("*.js")):
        for name in _imports(_read(path), "../app.js"):
            assert name in exports, f"{path.name} imports {name} not exported by app.js"


def test_app_js_imports_each_moved_symbol_from_its_view_module():
    app = _read(STATIC / "app.js")
    for filename, names in MOVED.items():
        imported = _imports(app, f"./views/{filename}")
        for name in names:
            assert name in imported, (filename, name)
            assert f"function {name}(" in _read(VIEWS / filename), (filename, name)


def test_moved_symbols_are_no_longer_defined_in_app_js():
    app = _read(STATIC / "app.js")
    for names in MOVED.values():
        for name in names:
            assert f"function {name}(" not in app, name


def test_app_js_is_meaningfully_slimmed_by_the_extraction():
    lines = len(_read(STATIC / "app.js").splitlines())
    assert lines < APP_JS_LINES_BEFORE_WP8203A - 350, lines


def test_new_view_modules_have_no_top_level_side_effects_on_app_state():
    for filename in ("help.js", "benchmarks.js", "security.js", "permission.js"):
        src = _read(VIEWS / filename)
        assert not re.search(r"^(?:PDC|window|S)\.", src, flags=re.M), filename


def test_trace_popout_still_lazy_loads_the_trace_view_from_app_js():
    app = _read(STATIC / "app.js")
    assert "import('./views/trace.js')" in app
    assert "PopoutAgents" in app


# --------------------------------------------------------- offline shell (SW)
def test_service_worker_precaches_every_view_module_for_offline_use():
    sw = _read(STATIC / "sw.js")
    shell = re.search(r"const SHELL = \[(.*?)\];", sw, flags=re.S)
    assert shell, "SHELL array not found"
    entries = set(re.findall(r"'([^']+)'", shell.group(1)))
    for path in sorted(VIEWS.glob("*.js")):
        assert f"/views/{path.name}" in entries, path.name
    assert "/app.js" in entries and "/settings.js" in entries


def test_service_worker_cache_name_was_bumped_for_the_new_modules():
    from pedacito import __version__

    sw = _read(STATIC / "sw.js")
    assert f"const PED_VERSION = '{__version__}';" in sw
    assert "const CACHE_PREFIX = 'pedacito-shell-';" in sw
    assert "const CACHE = `${CACHE_PREFIX}${PED_VERSION}`;" in sw
    assert "'pedacito-shell-v1'" not in sw
    assert "'pedacito-shell-v2'" not in sw
    assert "SHELL.includes(url.pathname)" in sw


# ---------------------------------------------------- browser smoke (optional)
@requires_pw
def test_moved_views_render_without_page_errors_in_a_real_browser(gui):  # noqa: F811
    from playwright.sync_api import sync_playwright

    errors: list[str] = []
    base = f"http://127.0.0.1:{gui.port}/"
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 800})
            page.on("pageerror", lambda err: errors.append(f"pageerror: {err}"))
            page.on("console", lambda msg: errors.append(f"console: {msg.text}")
                    if msg.type == "error" else None)

            # app.js opens an auto-setup Settings modal (callSettings
            #({_autoSetup:true})) whenever /api/state reports needs_setup and
            # sessionStorage 'pedacito_setup_shown' is unset. On a fresh gui
            # fixture that soft modal mounts asynchronously -- sometimes right
            # after the HelpDrawer focuses #helpInput -- and steals its focus,
            # so the "#helpInput:focus" wait raced and flaked under xdist/CPU
            # load. Seed the suppression key via an init script (runs before
            # the page's own scripts on every navigation, independent of when
            # the async state response lands) so the modal never mounts on
            # either navigation; the help/benchmarks/popout assertions and the
            # zero-console/page-errors assertion are unchanged.
            page.add_init_script(
                "try { sessionStorage.setItem('pedacito_setup_shown', '1'); }"
                " catch (e) {}")

            page.goto(base, wait_until="domcontentloaded", timeout=15000)
            page.wait_for_selector("#helpBtn", state="attached", timeout=15000)

            page.evaluate("document.getElementById('helpBtn').click()")
            page.wait_for_selector("#helpDrawer", state="attached", timeout=10000)
            page.wait_for_selector("#howPane", state="attached", timeout=10000)
            # The drawer's Escape listener is registered in its mount effect,
            # which also focuses #helpInput; wait for that before pressing Escape.
            page.wait_for_selector("#helpInput:focus", state="attached",
                                   timeout=10000)
            page.keyboard.press("Escape")
            page.wait_for_selector("#helpDrawer", state="detached", timeout=10000)

            page.evaluate("PDC.openBenchmarks && PDC.openBenchmarks()")
            page.wait_for_timeout(300)

            page.goto(base + "?view=agent&popout=1", wait_until="domcontentloaded",
                      timeout=15000)
            page.wait_for_selector("#popout .popout-head h2", state="attached",
                                   timeout=10000)
        finally:
            browser.close()
    assert errors == [], errors
