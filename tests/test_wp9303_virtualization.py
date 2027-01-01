"""WP-9303: Virtualized 10k+ file tree & file viewer + safe static monorepo discovery."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from pedacito import domcheck, workspace
from pedacito.gui import core

# ruff: noqa: F401
from test_gui import gui  # noqa: F401  (pytest fixture: isolated live server)

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "pedacito" / "gui" / "static"
WORKSPACE_JS = STATIC / "views" / "workspace.js"
FILE_VIEWER_JS = STATIC / "views" / "file_viewer.js"

_HAS_PW = domcheck.available()[0]
requires_pw = pytest.mark.skipif(
    not _HAS_PW, reason="Playwright + Chromium not installed"
)
requires_node = pytest.mark.skipif(
    shutil.which("node") is None, reason="node not available on PATH"
)


def _extract_pure_js_helpers() -> str:
    """Extract pure helper functions from workspace.js & file_viewer.js for Node unit tests."""
    ws_src = WORKSPACE_JS.read_text(encoding="utf-8")
    fv_src = FILE_VIEWER_JS.read_text(encoding="utf-8")

    # Grab pure helper declarations from workspace.js (between the header comment and renameWorkspaceFile)
    ws_start = ws_src.index("function computeVirtualWindow(")
    ws_end = ws_src.index("function renameWorkspaceFile(")
    ws_helpers = ws_src[ws_start:ws_end]

    # Grab _fastNameCmp, buildTree, countTreeFiles, flattenVisibleTree from file_viewer.js
    cmp_start = fv_src.index("function _fastNameCmp(")
    cmp_end = fv_src.index("function insertFileRef(")
    cmp_helper = fv_src[cmp_start:cmp_end]

    tree_start = fv_src.index("function buildTree(")
    tree_end = fv_src.index("function WorkspaceFilesView(")
    tree_helpers = fv_src[tree_start:tree_end]

    return "\n".join([ws_helpers, cmp_helper, tree_helpers])


# --------------------------------------------------------------------------- #
# 1. JS Syntax & Pure Virtualization / Tree State Unit Tests
# --------------------------------------------------------------------------- #

@requires_node
def test_js_syntax_node_check() -> None:
    for js_file in (WORKSPACE_JS, FILE_VIEWER_JS):
        proc = subprocess.run(
            ["node", "--check", str(js_file)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        assert proc.returncode == 0, f"node --check failed for {js_file.name}: {proc.stderr}"


@requires_node
def test_virtualization_window_and_tree_state_preservation_10k() -> None:
    helpers = _extract_pure_js_helpers()
    script = helpers + r"""
const assert = (cond, msg) => { if (!cond) throw new Error(msg || 'assertion failed'); };

// 1. Bounded window across 12,000 items at top, middle, and bottom
const total = 12000;
const rowH = 24;
const vpH = 480;
const overscan = 12;
const maxBounded = Math.ceil(vpH / rowH) + overscan * 2;

for (const scrollTop of [0, 144000, total * rowH - vpH, 99999999]) {
  const w = computeVirtualWindow({
    totalCount: total,
    scrollTop,
    viewportHeight: vpH,
    rowHeight: rowH,
    overscan,
  });
  const count = w.end - w.start;
  assert(count > 0 && count <= maxBounded, `window size ${count} exceeded bound ${maxBounded}`);
  assert(w.topPad === w.start * rowH, 'topPad mismatch');
  assert(w.bottomPad === (total - w.end) * rowH, 'bottomPad mismatch');
  assert(w.totalHeight === total * rowH, 'totalHeight mismatch');
}

// 2. Build & flatten 12,000 paths with all folders expanded
const paths = [];
for (let i = 0; i < 12000; i += 1) {
  const pkg = String(Math.floor(i / 100)).padStart(3, '0');
  const file = String(i).padStart(5, '0');
  paths.push(`packages/pkg_${pkg}/src/mod_${file}.py`);
}
const t0 = Date.now();
const tree = buildTree(paths);
const expanded = new Set();
const walk = [tree];
while (walk.length) {
  const n = walk.pop();
  for (const d of n.dirs.values()) { expanded.add(d.path); walk.push(d); }
}
const flat = flattenVisibleTree(tree, expanded, false, new Set(['packages/pkg_000/src/mod_00000.py']));
const elapsed = Date.now() - t0;
assert(flat.length > 12000, `expected >12000 rows, got ${flat.length}`);
assert(elapsed < 2000, `buildTree+flattenVisibleTree took too long: ${elapsed}ms`);

// 3. Scroll anchor preservation when rows are inserted before anchor
const anchor = captureScrollAnchor(flat, 24000, rowH, (r) => r.id);
assert(anchor.index === 1000 && anchor.id === flat[1000].id, 'captured anchor mismatch');
const prepended = [{ id: 'd:000_new', kind: 'dir' }, { id: 'f:000_new/a.py', kind: 'file' }, ...flat];
const adjustedTop = resolveAnchoredScrollTop(prepended, anchor, 24000, rowH, vpH, (r) => r.id, '');
assert(adjustedTop === 1002 * rowH, `expected anchored scrollTop ${1002 * rowH}, got ${adjustedTop}`);

// 4. Rename state preservation (selection, scrollAnchor, expandedDirs, files)
const renamed = reconcileTreeRename({
  files: ['packages/pkg_001/src/mod_00100.py', 'packages/pkg_001/src/other.py'],
  selectedId: 'f:packages/pkg_001/src/mod_00100.py',
  scrollAnchor: { id: 'f:packages/pkg_001/src/mod_00100.py', offset: 4, index: 3 },
  expandedDirs: new Set(['packages', 'packages/pkg_001', 'packages/pkg_001/src']),
}, 'packages/pkg_001/src/mod_00100.py', 'packages/pkg_001/renamed/mod_new.py');

assert(renamed.selectedId === 'f:packages/pkg_001/renamed/mod_new.py', 'selectedId not remapped');
assert(renamed.scrollAnchor.id === 'f:packages/pkg_001/renamed/mod_new.py', 'scrollAnchor not remapped');
assert(renamed.expandedDirs.has('packages/pkg_001/renamed'), 'new parent dir not expanded');
assert(renamed.files.includes('packages/pkg_001/renamed/mod_new.py'), 'files list not remapped');

// 5. Keyboard traversal bounds (ArrowUp, ArrowDown, Home, End)
const s0 = stepLinearSelection(flat, '', 'ArrowDown', (r) => r.id);
assert(s0.index === 0, 'ArrowDown from empty should select 0');
const sEnd = stepLinearSelection(flat, s0.id, 'End', (r) => r.id);
assert(sEnd.index === flat.length - 1, 'End should select last');
const sEndClamp = stepLinearSelection(flat, sEnd.id, 'ArrowDown', (r) => r.id);
assert(sEndClamp.index === flat.length - 1, 'ArrowDown at End should clamp');
const sHome = stepLinearSelection(flat, sEnd.id, 'Home', (r) => r.id);
assert(sHome.index === 0, 'Home should select 0');
const sUpClamp = stepLinearSelection(flat, sHome.id, 'ArrowUp', (r) => r.id);
assert(sUpClamp.index === 0, 'ArrowUp at Home should clamp');

console.log(JSON.stringify({ ok: true, flatCount: flat.length, elapsedMs: elapsed }));
"""
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0, f"Node unit test failed:\n{proc.stderr}\n{proc.stdout}"
    data = json.loads(proc.stdout.strip().splitlines()[-1])
    assert data["ok"] is True
    assert data["flatCount"] > 12000


# --------------------------------------------------------------------------- #
# 2. Safe Static Monorepo Package Discovery (pnpm / nx / turbo)
# --------------------------------------------------------------------------- #

def test_monorepo_discovery_pnpm_static(tmp_path: Path) -> None:
    (tmp_path / "package.json").write_text('{"name": "mono-root", "private": true}\n', encoding="utf-8")
    (tmp_path / "pnpm-workspace.yaml").write_text(
        "packages:\n"
        "  - 'packages/*' # ui & core\n"
        '  - "apps/*"\n'
        "  - '!packages/ignored'\n"
        "  - !!python/object/apply:os.system ['echo pwned']\n"
        "catalog:\n"
        "  - should-not-be-read\n",
        encoding="utf-8",
    )
    for rel, name in (
        ("packages/ui", "@acme/ui"),
        ("packages/core", "@acme/core"),
        ("packages/ignored", "@acme/ignored"),
        ("apps/web", "@acme/web"),
    ):
        d = tmp_path / rel
        d.mkdir(parents=True)
        (d / "package.json").write_text(
            json.dumps({"name": name, "version": "1.2.3", "private": True}),
            encoding="utf-8",
        )
    # Directory without package.json should not be reported as a pnpm package
    (tmp_path / "packages" / "empty_dir").mkdir(parents=True)

    info = workspace.discover_monorepo_packages(tmp_path)
    assert info["tools"] == ["pnpm"]
    by_path = {p["path"]: p for p in info["packages"]}
    assert set(by_path) == {"apps/web", "packages/core", "packages/ui"}
    assert by_path["packages/ui"]["name"] == "@acme/ui"
    assert by_path["packages/ui"]["version"] == "1.2.3"
    assert by_path["packages/ui"]["tools"] == ["pnpm"]
    assert by_path["packages/ui"]["manifest"] == "packages/ui/package.json"


def test_monorepo_discovery_nx_static(tmp_path: Path) -> None:
    (tmp_path / "nx.json").write_text('{"npmScope": "acme"}\n', encoding="utf-8")
    (tmp_path / "apps" / "api").mkdir(parents=True)
    (tmp_path / "apps" / "api" / "project.json").write_text(
        json.dumps({"name": "api", "projectType": "application", "tags": ["scope:api"]}),
        encoding="utf-8",
    )
    (tmp_path / "libs" / "shared").mkdir(parents=True)
    (tmp_path / "libs" / "shared" / "project.json").write_text(
        json.dumps({"name": "shared-lib", "projectType": "library", "tags": ["scope:shared"]}),
        encoding="utf-8",
    )

    info = workspace.discover_monorepo_packages(tmp_path)
    assert info["tools"] == ["nx"]
    by_path = {p["path"]: p for p in info["packages"]}
    assert set(by_path) == {"apps/api", "libs/shared"}
    assert by_path["apps/api"]["name"] == "api"
    assert by_path["apps/api"]["kind"] == "application"
    assert by_path["apps/api"]["tags"] == ["scope:api"]
    assert by_path["libs/shared"]["kind"] == "library"
    assert by_path["libs/shared"]["manifest"] == "libs/shared/project.json"


def test_monorepo_discovery_turbo_static(tmp_path: Path) -> None:
    (tmp_path / "turbo.json").write_text('{"tasks": {"build": {"dependsOn": ["^build"]}}}\n', encoding="utf-8")
    (tmp_path / "package.json").write_text(
        json.dumps({"name": "turbo-repo", "private": True, "workspaces": {"packages": ["packages/*"]}}),
        encoding="utf-8",
    )
    (tmp_path / "packages" / "sdk").mkdir(parents=True)
    (tmp_path / "packages" / "sdk" / "package.json").write_text(
        json.dumps({"name": "@acme/sdk", "version": "0.4.0"}),
        encoding="utf-8",
    )

    info = workspace.discover_monorepo_packages(tmp_path)
    assert info["tools"] == ["turbo"]
    assert len(info["packages"]) == 1
    pkg = info["packages"][0]
    assert pkg["name"] == "@acme/sdk"
    assert pkg["path"] == "packages/sdk"
    assert pkg["tools"] == ["turbo"]


def test_monorepo_discovery_zero_code_execution_and_path_containment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proj = tmp_path / "repo"
    proj.mkdir()
    outside = tmp_path / "outside_pkg"
    outside.mkdir()
    (outside / "package.json").write_text('{"name": "escaped"}\n', encoding="utf-8")
    (outside / "project.json").write_text('{"name": "escaped-nx"}\n', encoding="utf-8")

    # Symlink escape + node_modules trap + traversal patterns
    (proj / "packages").mkdir()
    try:
        (proj / "packages" / "escape_link").symlink_to(outside, target_is_directory=True)
    except OSError:
        pass
    (proj / "node_modules" / "evil").mkdir(parents=True)
    (proj / "node_modules" / "evil" / "project.json").write_text('{"name": "evil"}\n', encoding="utf-8")

    # Executable JS configs that must NEVER be imported or executed
    marker = tmp_path / "executed.marker"
    (proj / "nx.config.js").write_text(
        f"require('fs').writeFileSync({str(marker)!r}, '1');\n", encoding="utf-8"
    )
    (proj / "turbo.config.js").write_text("throw new Error('must not run');\n", encoding="utf-8")

    (proj / "pnpm-workspace.yaml").write_text(
        "packages:\n  - 'packages/*'\n  - '../outside_pkg'\n", encoding="utf-8"
    )
    (proj / "turbo.json").write_text('{"tasks": {}}\n', encoding="utf-8")
    (proj / "nx.json").write_text("{}\n", encoding="utf-8")
    (proj / "package.json").write_text(
        json.dumps({"name": "root", "workspaces": ["packages/*", "../outside_pkg"]}),
        encoding="utf-8",
    )
    (proj / "packages" / "safe").mkdir()
    (proj / "packages" / "safe" / "package.json").write_text('{"name": "@acme/safe"}\n', encoding="utf-8")
    (proj / "packages" / "safe" / "project.json").write_text('{"name": "@acme/safe", "projectType": "library"}\n', encoding="utf-8")

    def _forbid(*args, **kwargs):
        raise AssertionError("monorepo discovery must never spawn subprocesses")

    monkeypatch.setattr(subprocess, "run", _forbid)
    monkeypatch.setattr(subprocess, "Popen", _forbid)
    monkeypatch.setattr(os, "system", _forbid)

    info = workspace.discover_monorepo_packages(proj)
    assert not marker.exists()
    assert info["tools"] == ["nx", "pnpm", "turbo"]
    assert [p["path"] for p in info["packages"]] == ["packages/safe"]
    assert info["packages"][0]["tools"] == ["nx", "pnpm", "turbo"]
    assert info["packages"][0]["manifests"] == [
        "packages/safe/package.json",
        "packages/safe/project.json",
    ]


# --------------------------------------------------------------------------- #
# 3. GUI Routes, State Exposure & 10k+ File Listing
# --------------------------------------------------------------------------- #

def test_monorepo_exposed_in_gui_state_and_routes(gui, tmp_path: Path) -> None:  # noqa: F811
    proj = tmp_path / "mono_gui"
    proj.mkdir()
    (proj / "pnpm-workspace.yaml").write_text("packages:\n  - packages/*\n", encoding="utf-8")
    (proj / "package.json").write_text('{"name": "mono-gui", "private": true}\n', encoding="utf-8")
    (proj / "packages" / "alpha").mkdir(parents=True)
    (proj / "packages" / "alpha" / "package.json").write_text('{"name": "@gui/alpha"}\n', encoding="utf-8")

    core.STATE.set_root(proj)
    st_code, state = gui.get("/api/state")
    assert st_code == 200
    assert state["monorepo"]["tools"] == ["pnpm"]
    assert [p["name"] for p in state["monorepo"]["packages"]] == ["@gui/alpha"]
    assert [p["name"] for p in state["monorepo_packages"]] == ["@gui/alpha"]

    f_code, files_payload = gui.get("/api/files?refresh=1")
    assert f_code == 200
    assert files_payload["monorepo"]["tools"] == ["pnpm"]
    assert [p["path"] for p in files_payload["monorepo_packages"]] == ["packages/alpha"]

    p_code, pkg_payload = gui.get("/api/workspace/packages")
    assert p_code == 200 and pkg_payload["ok"] is True
    assert pkg_payload["tools"] == ["pnpm"]
    assert [p["name"] for p in pkg_payload["packages"]] == ["@gui/alpha"]


def test_project_files_supports_10k_plus_files(gui, tmp_path: Path) -> None:  # noqa: F811
    proj = tmp_path / "big_10k_proj"
    proj.mkdir()
    for d in range(100):
        sub = proj / f"dir_{d:03d}"
        sub.mkdir()
        for f in range(101):
            (sub / f"f_{d:03d}_{f:03d}.py").write_bytes(b"")

    core.STATE.set_root(proj)
    code, payload = gui.get("/api/files?refresh=1")
    assert code == 200
    assert len(payload["files"]) == 10100
    assert payload["truncated"] is False


# --------------------------------------------------------------------------- #
# 4. Headless Chromium DOM Virtualization Tests (10k+ tree & 10k+ line viewer)
# --------------------------------------------------------------------------- #

@pytest.mark.slow
@requires_pw
def test_virtualized_file_tree_and_viewer_10k_dom_bounded(gui, tmp_path: Path) -> None:  # noqa: F811
    from playwright.sync_api import sync_playwright

    proj = tmp_path / "virt_dom_proj"
    proj.mkdir()
    (proj / "pnpm-workspace.yaml").write_text("packages:\n  - packages/*\n", encoding="utf-8")
    (proj / "package.json").write_text('{"name": "virt-mono", "private": true}\n', encoding="utf-8")
    (proj / "packages" / "core").mkdir(parents=True)
    (proj / "packages" / "core" / "package.json").write_text('{"name": "@virt/core"}\n', encoding="utf-8")

    # Create 10,500 real files across 100 directories + a real 10,500-line file
    for d in range(100):
        sub = proj / "src" / f"mod_{d:03d}"
        sub.mkdir(parents=True)
        for f in range(105):
            (sub / f"item_{d:03d}_{f:03d}.py").write_bytes(b"")

    # Create a real 10,500-line file for the virtualized file viewer
    lines_txt = "\n".join(f"const line_{i} = {i}; // sample code line" for i in range(1, 10501)) + "\n"
    (proj / "packages" / "core" / "big.js").write_text(lines_txt, encoding="utf-8")

    core.STATE.set_root(proj)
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
            page.add_init_script("localStorage.setItem('pedacito_setup_shown','1');")
            page.goto(base, wait_until="domcontentloaded", timeout=20000)
            page.wait_for_function(
                "() => window.PDC && PDC.S && PDC.S.statusLoaded === true",
                timeout=15000,
            )
            for _ in range(3):
                if page.locator(".overlay").count() == 0:
                    break
                page.keyboard.press("Escape")
                page.wait_for_timeout(80)
            page.wait_for_selector("#wsFiles .ft-tree", state="visible", timeout=15000)
            page.wait_for_function(
                "() => Array.isArray(PDC.S.ws.files) && PDC.S.ws.files.length >= 10504",
                timeout=15000,
            )
            page.wait_for_function(
                "() => (document.querySelector('#wsFiles .ws-foot')?.textContent || '').includes('10,504')",
                timeout=10000,
            )

            # Expand all 100+ folders so >10,600 tree rows exist logically
            page.locator("#wsFiles .ft-bar button", has_text="Expand").click()
            page.wait_for_function(
                "() => document.querySelectorAll('#wsFiles .ft-tree .wsrow').length > 5",
                timeout=10000,
            )

            tree_dom_top = page.locator("#wsFiles .ft-tree .wsrow").count()
            assert 5 < tree_dom_top <= 80, f"Unbounded tree DOM at top: {tree_dom_top}"

            # Scroll deep into the 10k tree and verify DOM remains bounded & indices advance
            page.evaluate(
                """() => {
                    const el = document.querySelector('#wsFiles .ft-tree');
                    el.scrollTop = 120000;
                    el.dispatchEvent(new Event('scroll'));
                }"""
            )
            page.wait_for_function(
                """() => {
                    const first = document.querySelector('#wsFiles .ft-tree .wsrow');
                    return first && Number(first.getAttribute('data-row-index')) > 4000;
                }""",
                timeout=10000,
            )
            tree_dom_mid = page.locator("#wsFiles .ft-tree .wsrow").count()
            assert 5 < tree_dom_mid <= 80, f"Unbounded tree DOM at mid: {tree_dom_mid}"

            # Keyboard traversal (Home -> ArrowDown -> End)
            tree_el = page.locator("#wsFiles .ft-tree")
            tree_el.focus()
            page.keyboard.press("Home")
            page.wait_for_function(
                "() => document.querySelector('#wsFiles .ft-tree .wsrow[aria-selected=\"true\"]')?.getAttribute('data-row-index') === '0'",
                timeout=5000,
            )
            page.keyboard.press("ArrowDown")
            page.wait_for_function(
                "() => document.querySelector('#wsFiles .ft-tree .wsrow[aria-selected=\"true\"]')?.getAttribute('data-row-index') === '1'",
                timeout=5000,
            )
            page.keyboard.press("End")
            page.wait_for_function(
                "() => Number(document.querySelector('#wsFiles .ft-tree .wsrow[aria-selected=\"true\"]')?.getAttribute('data-row-index')) > 10000",
                timeout=5000,
            )
            sel_before_filter = page.evaluate("() => PDC.S.ws.selectedId")
            assert sel_before_filter

            # Rename preserves selection, scroll anchor, and bounded DOM
            await_rename = page.evaluate(
                """async () => {
                    const ws = await import('/static/views/workspace.js');
                    const prevSel = PDC.S.ws.selectedId;
                    const rel = prevSel.startsWith('f:') ? prevSel.slice(2) : '';
                    if (!rel) return { skipped: true };
                    const newRel = rel.replace(/\\.py$/, '_renamed.py');
                    ws.renameWorkspaceFile(rel, newRel);
                    return { prevSel, nextSel: PDC.S.ws.selectedId, newRel };
                }"""
            )
            assert await_rename.get("nextSel") == "f:" + await_rename["newRel"]
            assert page.locator("#wsFiles .ft-tree .wsrow").count() <= 80

            # Reload via rescan button preserves selection, expanded state, and bounded DOM
            page.locator("#wsFiles .ws-tools button[title='rescan the project folder']").click()
            page.wait_for_function(
                "() => !PDC.S.ws.loading && document.querySelectorAll('#wsFiles .ft-tree .wsrow').length <= 80",
                timeout=10000,
            )

            # Re-select a real file before filter check
            page.keyboard.press("End")
            page.wait_for_function(
                "() => Number(document.querySelector('#wsFiles .ft-tree .wsrow[aria-selected=\"true\"]')?.getAttribute('data-row-index')) > 10000",
                timeout=5000,
            )
            sel_before_filter = page.evaluate("() => PDC.S.ws.selectedId")

            # Search/filter preserves bounded DOM & restores state when cleared
            filter_input = page.locator("#wsFiles .ws-tools input[type='text']")
            filter_input.fill("big.js")
            page.wait_for_function(
                "() => document.querySelectorAll('#wsFiles .ft-tree .ft-file').length === 1",
                timeout=5000,
            )
            filter_input.fill("")
            page.wait_for_function(
                "() => document.querySelectorAll('#wsFiles .ft-tree .wsrow').length <= 80 && (document.querySelector('#wsFiles .ws-foot')?.textContent || '').includes('10,504')",
                timeout=5000,
            )
            assert page.evaluate("() => PDC.S.ws.selectedId") == sel_before_filter

            # Open real 10,500-line file in FileViewerModalBody
            filter_input.fill("big.js")
            page.wait_for_selector("#wsFiles .ft-file button.ws-open", state="visible", timeout=5000)
            page.locator("#wsFiles .ft-file button.ws-open").first.click()

            # File viewer modal opens on real 10,500-line file with bounded DOM
            page.wait_for_selector(".fv-code .pv-line", state="visible", timeout=10000)
            viewer_dom_top = page.locator(".fv-code .pv-line").count()
            assert 5 < viewer_dom_top <= 85, f"Unbounded viewer DOM at top: {viewer_dom_top}"

            # Scroll viewer to line ~5000
            page.evaluate(
                """() => {
                    const el = document.querySelector('.fv-code');
                    el.scrollTop = 90000;
                    el.dispatchEvent(new Event('scroll'));
                }"""
            )
            page.wait_for_function(
                """() => {
                    const first = document.querySelector('.fv-code .pv-line');
                    return first && Number(first.getAttribute('data-line')) > 4500;
                }""",
                timeout=10000,
            )
            viewer_dom_mid = page.locator(".fv-code .pv-line").count()
            assert 5 < viewer_dom_mid <= 85, f"Unbounded viewer DOM at mid: {viewer_dom_mid}"

            # Keyboard traversal in viewer (Home -> ArrowDown -> Shift+ArrowDown -> End)
            fv_el = page.locator(".fv-code")
            fv_el.focus()
            page.keyboard.press("Home")
            page.wait_for_function(
                "() => document.querySelector('.fv-code .pv-line[data-line=\"1\"]')?.classList.contains('sel')",
                timeout=5000,
            )
            page.keyboard.press("Shift+ArrowDown")
            page.wait_for_function(
                "() => document.querySelector('.fv-toolbar')?.textContent.includes('L1-L2')",
                timeout=5000,
            )
            page.keyboard.press("End")
            page.wait_for_function(
                "() => document.querySelector('.fv-code .pv-line[data-line=\"10500\"]') !== null",
                timeout=5000,
            )
            viewer_dom_end = page.locator(".fv-code .pv-line").count()
            assert 5 < viewer_dom_end <= 85, f"Unbounded viewer DOM at end: {viewer_dom_end}"

            # Search/filter inside viewer
            page.locator(".fv-search").fill("line_9999")
            page.wait_for_function(
                "() => document.querySelectorAll('.fv-code .pv-line').length === 1 && document.querySelector('.fv-code .pv-line')?.getAttribute('data-line') === '9999'",
                timeout=5000,
            )
            page.locator(".fv-search").fill("")
            page.wait_for_function(
                "() => document.querySelectorAll('.fv-code .pv-line').length <= 85",
                timeout=5000,
            )
            page.keyboard.press("Escape")
        finally:
            browser.close()
    assert errors == [], errors
