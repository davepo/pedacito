"""WP-9705B cross-review contract tests: workspace & session organization GUI.

Covers the shared GUI contract from Plan 06 (WP-9705 Part B) without needing
a real browser by default:

  A. Static JS/CSS/UI contract
     - every ``pedacito/gui/static`` ES module parses under node;
     - ``views/sessions.js`` wires the workspace switcher, grouped session
       sections, row badges, quick filter chips, bulk toolbar, the linked
       worktree/checkpoint drawer with dry-run cleanup, and the endpoints
       that back them; Cancel buttons stay plain (``common.cancel``, never a
       persona label);
     - ``styles/components.css`` carries the responsive breakpoints,
       focus-visible styles and no fixed-width overflow offenders;
     - all 7 locale catalogs ship the new WP-9705B keys with placeholder
       parity and real translations (not English copies).
  B. Node behavioural tests
     - ``normalizeWorkspacePath`` / ``dedupeWorkspacePaths`` extracted from
       sessions.js and executed under node (canonical paths, order, empty
       drop, duplicate collapse);
     - session grouping incl. fork/parent nesting and pinned-not-duplicated
       when a grouping helper is exported; static markup assertions otherwise.
  C. Backend integration through the real ``gui`` server fixture: 50+ seeded
     sessions, search/list filters, folder CRUD, bulk archive, sub-100 ms
     median search latency, and graceful ``/api/worktrees`` +
     ``/api/checkpoints`` smokes.
  D. Playwright layout sweep (skips cleanly when playwright/chromium is
     missing): zero horizontal overflow at 1180x820, 980x700, 720x480 and
     375x812 plus a visible sidebar when opened.

Run with ``python -m pytest tests/test_wp9705_session_org_gui.py -q``.
"""

from __future__ import annotations

import json
import re
import shutil
import statistics
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = ROOT / "tests"
STATIC = ROOT / "pedacito" / "gui" / "static"
STYLES = STATIC / "styles"
LOCALES = ROOT / "pedacito" / "locales"

for _p in (str(ROOT), str(TESTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from pedacito.gui import core as gui_core  # noqa: E402

# `gui` below is test_gui's real-server fixture; pytest injects it per test.
# ruff: noqa: F811
from test_gui import gui  # noqa: F401

NODE = shutil.which("node")
requires_node = pytest.mark.skipif(NODE is None, reason="node is not installed")

VIEWPORTS = [(1180, 820), (980, 700), (720, 480), (375, 812)]


def _read(rel: str) -> str:
    return (STATIC / rel).read_text(encoding="utf-8")


def _read_styles(name: str) -> str:
    return (STYLES / name).read_text(encoding="utf-8")


def _locale(code: str) -> dict:
    raw = (LOCALES / f"{code}.json").read_bytes()
    data = json.loads(raw.decode("utf-8"))
    assert isinstance(data, dict), f"{code}.json is not a JSON object"
    return data


# --------------------------------------------------------------------------- #
# node helpers
# --------------------------------------------------------------------------- #
def _node_module(script: str, *, timeout: int = 30) -> subprocess.CompletedProcess:
    """Execute an ES module script through node stdin (pattern from
    tests/test_gui_keyboard_focus.py: assertions run inside node itself)."""
    return subprocess.run(
        [NODE, "--input-type=module"],
        cwd=STATIC, input=script, capture_output=True, text=True,
        encoding="utf-8", timeout=timeout,
    )


def _extract_js_function(src: str, name: str) -> str | None:
    """Extract a top-level ``function``/arrow-const declaration by name.

    Handles export prefixes, async, and block-bodied arrows. Brace scanning
    skips strings, comments and escapes; template-literal ``${}`` interpolations
    are treated as opaque string content (acceptable for the small pure
    helpers this contract extracts)."""
    patterns = (
        rf"(?:export\s+)?(?:async\s+)?function\s+{re.escape(name)}\s*\(",
        rf"(?:export\s+)?const\s+{re.escape(name)}\s*=\s*(?:async\s*)?\(",
        rf"(?:export\s+)?(?:let|var)\s+{re.escape(name)}\s*=\s*(?:async\s*)?\(",
    )
    match = None
    for pat in patterns:
        match = re.search(pat, src)
        if match:
            break
    if not match:
        return None
    open_idx = src.find("{", match.end())
    if open_idx < 0:
        return None
    depth = 0
    quote = ""
    in_line = in_block = False
    i = open_idx
    n = len(src)
    while i < n:
        ch = src[i]
        nxt = src[i + 1] if i + 1 < n else ""
        if in_line:
            if ch == "\n":
                in_line = False
            i += 1
            continue
        if in_block:
            if ch == "*" and nxt == "/":
                in_block = False
                i += 2
                continue
            i += 1
            continue
        if quote:
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = ""
            i += 1
            continue
        if ch == "/" and nxt == "/":
            in_line = True
            i += 2
            continue
        if ch == "/" and nxt == "*":
            in_block = True
            i += 2
            continue
        if ch in "\"'`":
            quote = ch
            i += 1
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return src[match.start():i + 1]
        i += 1
    return None


# --------------------------------------------------------------------------- #
# A1. JS syntax gate
# --------------------------------------------------------------------------- #
@requires_node
def test_all_static_js_files_parse_with_node():
    js_files = sorted(STATIC.glob("*.js")) + sorted((STATIC / "views").glob("*.js"))
    assert js_files, "no JS files found under pedacito/gui/static"
    failures: list[str] = []
    for path in js_files:
        src = path.read_text(encoding="utf-8")
        proc = subprocess.run(
            [NODE, "--input-type=module", "--check", "-"],
            cwd=STATIC, input=src, capture_output=True, text=True,
            encoding="utf-8", timeout=60,
        )
        if proc.returncode == 0:
            continue
        # Fallback: let node pick the goal per file (classic bundles such as
        # vendor.js / sw.js are valid scripts even where strict module parse
        # complains about sloppy-mode leftovers).
        alt = subprocess.run(
            [NODE, "--check", str(path)], capture_output=True, text=True,
            encoding="utf-8", timeout=60,
        )
        if alt.returncode != 0:
            rel = path.relative_to(STATIC)
            failures.append(f"{rel}: {(proc.stderr or alt.stderr).strip()[:400]}")
    assert not failures, "JavaScript syntax errors:\n" + "\n".join(failures)


# --------------------------------------------------------------------------- #
# A2. sessions.js static UI contract
# --------------------------------------------------------------------------- #
def _missing_subtokens(src: str, tokens: list[str]) -> list[str]:
    return [t for t in tokens if t not in src]


def _enum_values_near(src: str, anchor: str, wanted: tuple[str, ...],
                      window: int = 300) -> set[str]:
    """Collect ``wanted`` values quoted anywhere near `anchor` occurrences
    (covers both inline attrs and group/chip lookup tables)."""
    found: set[str] = set()
    attr_re = re.compile(
        rf"{re.escape(anchor)}\s*=\s*['\"]({'|'.join(re.escape(w) for w in wanted)})['\"]")
    found.update(attr_re.findall(src))
    for m in re.finditer(re.escape(anchor), src):
        region = src[max(0, m.start() - window):m.start() + window]
        for word in wanted:
            if word in found:
                continue
            if re.search(rf"['\"`]{re.escape(word)}['\"`]", region):
                found.add(word)
    return found


def test_workspace_switcher_contract():
    src = _read("views/sessions.js")
    tokens = ["workspaceSwitcher", ".ws-switcher", ".ws-project",
              "data-workspace-path", "data-ws-pinned",
              "normalizeWorkspacePath", "dedupeWorkspacePaths",
              "pdc_pinned_projects_v1", "ws-branch-badge", "ws-worktree-badge"]
    missing = _missing_subtokens(src, tokens)
    assert not missing, (
        "views/sessions.js is missing workspace-switcher contract tokens: "
        f"{missing} (project switcher with pinned favorites, canonical-path "
        "dedupe, localStorage pins and branch/worktree badges)")


GROUP_SECTIONS = ("pinned", "folders", "needs_attention", "active", "archived")


def test_session_group_sections_are_collapsible_and_archived_default_closed():
    src = _read("views/sessions.js")
    values = _enum_values_near(src, "data-session-group", GROUP_SECTIONS)
    missing = [g for g in GROUP_SECTIONS if g not in values]
    assert not missing, (
        f"data-session-group sections incomplete: missing {missing}; "
        f"found {sorted(values)} (expected {list(GROUP_SECTIONS)})")
    assert "aria-expanded" in src, (
        "grouped section headers must expose aria-expanded for collapsible "
        "keyboard/AT traversal")
    collapsed_ok = (
        re.search(r"collaps\w*", src) is not None
        and re.search(r"archived[\s\S]{0,160}?false|false[\s\S]{0,160}?archived",
                      src) is not None)
    assert collapsed_ok, (
        "Archived sections must start collapsed by default (expect a "
        "collapsed/false state tied to the archived section)")


def test_session_row_nesting_and_badges_contract():
    src = _read("views/sessions.js")
    tokens = ["sess-child", "sess-fork", "data-parent-id",
              "sess-pill-model", "sess-branch-badge", "sess-turns"]
    missing = _missing_subtokens(src, tokens)
    assert not missing, (
        "views/sessions.js is missing row nesting/badge tokens: "
        f"{missing} (parent/fork nesting classes + data-parent-id, model "
        "pill, branch badge and turn count per row)")


def test_quick_filter_chips_contract():
    src = _read("views/sessions.js")
    wanted = ("folder", "tag", "branch", "model", "archived")
    values = _enum_values_near(src, "data-session-chip", wanted)
    missing = [w for w in wanted if w not in values]
    assert not missing, (
        f"data-session-chip quick filters incomplete: missing {missing}; "
        f"found {sorted(values)}")


def test_bulk_actions_and_selection_contract():
    src = _read("views/sessions.js")
    tokens = ["sessionBulkBar", "sessionBulkArchive", "sessionBulkDelete",
              "sessionBulkClear", "sess-select", "sess-folder-select",
              "sess-tag-chip", "sess-tag-input", "sess-act-pin",
              "sess-act-archive"]
    missing = _missing_subtokens(src, tokens)
    assert not missing, (
        "views/sessions.js is missing bulk-action/selection tokens: "
        f"{missing} (bulk bar + archive/delete/clear, row checkboxes, "
        "folder/tag editors, per-row pin/archive)")


def test_backend_endpoints_wired_contract():
    src = _read("views/sessions.js")
    endpoint_res = {
        "/api/sessions/bulk": r"sessions/bulk",
        "/api/sessions/folders": r"sessions/folders",
        "/api/sessions/<id>/folder": r"sessions/[\w${}.-]{0,48}/folder\b",
        "/api/sessions/<id>/tags": r"sessions/[\w${}.-]{0,48}/tags?\b",
        "/api/sessions/search": r"sessions/search",
        "/api/worktrees": r"/api/worktrees",
        "/api/worktrees/<name>/diff": r"worktrees/[\w${}.-]{0,48}/diff\b",
        "/api/worktrees/<name>/delete": r"worktrees/[\w${}.-]{0,48}/delete\b",
        "/api/checkpoints": r"/api/checkpoints",
        "/api/git/status": r"git/status",
    }
    missing = [label for label, pat in endpoint_res.items()
               if not re.search(pat, src)]
    assert not missing, (
        "views/sessions.js does not call the required endpoints: "
        f"{missing}")


def test_linked_drawer_and_dry_run_cleanup_contract():
    src = _read("views/sessions.js")
    drawer_ok = ("sessLinkedDrawer" in src) or ("sess-linked-drawer" in src)
    assert drawer_ok, (
        "linked worktree/checkpoint drawer element (#sessLinkedDrawer / "
        ".sess-linked-drawer) is missing from views/sessions.js")
    tokens = ["sess-linked-btn", "wt-cleanup-btn"]
    missing = _missing_subtokens(src, tokens)
    assert not missing, (
        f"views/sessions.js is missing linked-drawer action tokens: {missing}")
    assert re.search(r"dry[_-]?run|dryRun", src), (
        "worktree cleanup must fetch a dry-run preview before the delete "
        "confirm modal (no dry_run/dryRun reference found)")


def test_plain_cancel_across_persona_packs():
    sessions = _read("views/sessions.js")
    app = _read("app.js")
    assert "common.cancel" in sessions or "common.cancel" in app, (
        "the session org UI must label its Cancel button with the plain "
        "'common.cancel' translation key")
    # The shared confirm machinery keeps a plain Cancel available.
    assert "PDC.t('common.cancel'" in app, (
        "app.js PDC.confirm must source its Cancel label from "
        "'common.cancel' (plain across persona packs)")
    for bad in ("personaLabel('cancel'", 'personaLabel("cancel"'):
        assert bad not in sessions, (
            f"views/sessions.js must not render a persona-flavoured Cancel "
            f"({bad}); bulk dialogs use the plain Cancel label")
    assert ("PDC.confirm" in sessions) or ("PDC.modal" in sessions), (
        "bulk archive/delete flows need an explicit confirm modal "
        "(PDC.confirm/PDC.modal reference expected in views/sessions.js)")


def test_session_search_debounce_at_most_100ms():
    src = _read("views/sessions.js")
    assert "sessionSearch" in src, (
        "#sessionSearch unified search input is missing from "
        "views/sessions.js")
    best: int | None = None
    for m in re.finditer(r"#sessionSearch|sessionSearch", src):
        region = src[max(0, m.start() - 200):m.start() + 800]
        for tm in re.finditer(r"setTimeout\s*\([\s\S]*?,\s*(\d{1,4})\s*\)",
                              region):
            best = int(tm.group(1)) if best is None \
                else min(best, int(tm.group(1)))
    for cm in re.finditer(r"(?:DEBOUNCE|debounce[A-Za-z]*)\s*=\s*(\d{1,4})\b",
                          src):
        best = int(cm.group(1)) if best is None else min(best, int(cm.group(1)))
    assert best is not None and best <= 100, (
        f"#sessionSearch debounce must be <=100 ms (found {best}); the "
        "search/filter UX contract requires instant-feeling queries")


# --------------------------------------------------------------------------- #
# A3. CSS contract (styles/components.css, not app.css)
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("width", [980, 720, 480])
def test_components_css_has_responsive_breakpoint(width: int):
    css = _read_styles("components.css")
    assert re.search(rf"@media[^{{}}]*max-width\s*:\s*{width}px", css), (
        f"styles/components.css lacks an @media (max-width: {width}px) "
        "breakpoint required by the WP-9705B responsive layout")


def test_components_css_focus_visible_styles():
    css = _read_styles("components.css")
    assert ":focus-visible" in css, (
        "styles/components.css must carry :focus-visible styles for the new "
        "session/workspace controls (keyboard navigation contract)")


def test_high_contrast_theme_hooks_present():
    combined = "\n".join(_read_styles(p.name)
                         for p in sorted(STYLES.glob("*.css")))
    tokens = {"data-high-contrast": "data-high-contrast" in combined,
              "high_contrast_dark": "high_contrast_dark" in combined,
              "high_contrast_light": "high_contrast_light" in combined}
    present = sum(tokens.values())
    assert present >= 2, (
        f"WCAG AAA high-contrast hooks missing from styles/*.css "
        f"({tokens}); the session org UI must stay usable under "
        "high_contrast_dark / high_contrast_light")


def _css_min_width_offenders(css: str, *, threshold_px: int = 400) -> list[str]:
    """Fixed min-width declarations >= threshold_px on layout selectors
    (sidebar/switcher/session rail/drawer) that would force horizontal
    overflow. Rules nested inside @media/@supports preludes are skipped:
    gated min-widths are deliberate responsive behaviour."""
    offenders: list[str] = []
    sel_keywords = re.compile(
        r"sidebar|switcher|sessions?|sess-|#ws\b|\bws-|drawer|rail", re.I)
    stack: list[tuple[str, bool]] = []  # (selector text, is_at_rule)
    buf = ""
    for ch in css:
        if ch == "{":
            sel = buf.strip()
            stack.append((sel, sel.startswith("@")))
            buf = ""
        elif ch == "}":
            if stack:
                stack.pop()
            buf = ""
        elif ch in ";\n":
            dm = re.match(r"\s*min-width\s*:\s*(\d+(?:\.\d+)?)px", buf)
            if dm and float(dm.group(1)) >= threshold_px:
                gated = any(is_at for _sel, is_at in stack)
                inner_sel = next((sel for sel, is_at in reversed(stack)
                                  if not is_at), "")
                if not gated and sel_keywords.search(inner_sel):
                    offenders.append(
                        f"{inner_sel.strip()[:80]} {{ min-width: "
                        f"{dm.group(1)}px }}")
            buf = ""
        else:
            buf += ch
    return offenders


def test_no_fixed_width_overflow_offenders_in_layout_css():
    problems: list[str] = []
    for path in sorted(STYLES.glob("*.css")):
        problems += [f"{path.name}: {off}"
                     for off in _css_min_width_offenders(
                         path.read_text(encoding="utf-8"))]
    app_css = (STATIC / "app.css").read_text(encoding="utf-8")
    problems += [f"app.css: {off}"
                 for off in _css_min_width_offenders(app_css)]
    assert not problems, (
        "fixed-width overflow offenders on sidebar/session layout:\n"
        + "\n".join(problems))


def test_app_css_stays_within_line_budget():
    lines = (STATIC / "app.css").read_text(encoding="utf-8").splitlines()
    assert len(lines) <= 1000, (
        f"app.css grew to {len(lines)} lines (>1000); WP-9705B component "
        "styles belong in styles/components.css instead")


# --------------------------------------------------------------------------- #
# A4. Locale parity for the WP-9705B key list
# --------------------------------------------------------------------------- #
LANGUAGES = ("en", "es", "fr", "de", "pt-br", "ja", "zh")
COMMUNITY_LANGUAGES = ("fr", "de", "pt-br", "ja", "zh")

WORKSPACE_KEY_SUFFIXES = (
    "title", "current", "pinned", "recent", "pin", "unpin", "group",
    "branch", "worktree", "empty")
SESSION_KEY_SUFFIXES = (
    "groups_pinned", "folders", "needs_attention", "active", "archived",
    "folder_new", "folder_name", "move_folder", "unfiled", "tags", "tag_add",
    "tag_remove", "pin", "unpin", "archive", "unarchive", "rename", "save",
    "cancel", "select_session", "selected_count", "bulk_archive",
    "bulk_delete", "bulk_clear", "bulk_confirm_archive",
    "bulk_confirm_delete", "filters", "filter_folder", "filter_tag",
    "filter_branch", "filter_model", "filter_archived", "clear_filters",
    "turn_count", "linked_title", "linked_worktree", "linked_checkpoint",
    "cleanup", "cleanup_preview", "cleanup_confirm", "cleanup_dirty_warn",
    "cleanup_done", "no_linked", "search_hint", "archived_collapsed")


def _resolve_key(catalog: dict, suffix: str, namespace: str) -> str | None:
    """Find the catalog key for a suffix under its primary namespace, falling
    back to the sibling workspace namespace (GLM owns the exact split)."""
    candidates = (f"gui.{namespace}.{suffix}",)
    if namespace == "session":
        candidates += (f"gui.workspace.{suffix}",)
    for key in candidates:
        if key in catalog:
            return key
    return None


def test_seven_locale_catalogs_keep_identical_key_sets_and_placeholders():
    en = _locale("en")
    ph_re = re.compile(r"\{([^{}]+)\}")
    for code in LANGUAGES[1:]:
        other = _locale(code)
        missing = sorted(set(en) - set(other))
        extra = sorted(set(other) - set(en))
        assert not missing and not extra, (
            f"{code}.json key drift: missing={missing[:10]} extra={extra[:10]}")
        mismatches = [(k, sorted(set(ph_re.findall(en[k]))),
                       sorted(set(ph_re.findall(other[k]))))
                      for k in en if set(ph_re.findall(en[k]))
                      != set(ph_re.findall(other[k]))]
        assert not mismatches, f"{code}.json placeholder drift: {mismatches[:5]}"


def test_wp9705_locale_keys_ship_everywhere_with_real_translations():
    catalogs = {code: _locale(code) for code in LANGUAGES}
    missing_report: list[str] = []
    resolved: dict[str, dict[str, str]] = {}  # suffix -> lang -> key
    for suffix in WORKSPACE_KEY_SUFFIXES:
        resolved[suffix] = {}
        for code in LANGUAGES:
            key = _resolve_key(catalogs[code], suffix, "workspace")
            if key is None:
                missing_report.append(f"{code}.json: gui.workspace.{suffix}")
            else:
                resolved[suffix][code] = key
    for suffix in SESSION_KEY_SUFFIXES:
        resolved[suffix] = {}
        for code in LANGUAGES:
            key = _resolve_key(catalogs[code], suffix, "session")
            if key is None:
                missing_report.append(f"{code}.json: gui.session.{suffix} "
                                      "(or gui.workspace fallback)")
            else:
                resolved[suffix][code] = key
    assert not missing_report, (
        "WP-9705B locale keys missing from catalogs:\n"
        + "\n".join(sorted(set(missing_report))))

    # Values are non-empty translated strings everywhere.
    empties = [(s, code) for s, per_lang in resolved.items()
               for code, key in per_lang.items()
               if not str(catalogs[code][key]).strip()]
    assert not empties, f"empty WP-9705B values: {empties}"

    # {count} placeholder parity for the two parameterised keys.
    for suffix in ("selected_count", "turn_count"):
        for code in LANGUAGES:
            key = resolved[suffix][code]
            names = set(re.findall(r"\{([^{}]+)\}", catalogs[code][key]))
            assert names == {"count"}, (
                f"{code}.json {key} must carry exactly the {{count}} "
                f"placeholder (found {sorted(names)})")

    # Spanish mirrors every phrase; community locales are not blanket
    # English copies. Keys whose EN value carries no letters (pure numbers /
    # placeholders) are exempt from the difference requirement.
    def _lettered(text: str) -> bool:
        return bool(re.search(r"[A-Za-z]", text))

    es_same = []
    differing_pairs = total_pairs = 0
    for suffix, per_lang in resolved.items():
        en_val = catalogs["en"][per_lang["en"]]
        es_val = catalogs["es"][per_lang["es"]]
        if _lettered(en_val) and es_val.strip() == en_val.strip():
            es_same.append(suffix)
        for code in COMMUNITY_LANGUAGES:
            total_pairs += 1
            if _lettered(en_val) \
                    and catalogs[code][per_lang[code]].strip() != en_val.strip():
                differing_pairs += 1
    assert not es_same, (
        f"es.json copied English verbatim for: {es_same} (Spanish is a "
        "maintained full mirror and must translate these phrases)")
    ratio = differing_pairs / max(total_pairs, 1)
    assert ratio >= 0.5, (
        f"community locales look like English copies: only "
        f"{differing_pairs}/{total_pairs} translated ({ratio:.0%} < 50%)")


# --------------------------------------------------------------------------- #
# B1. Pure-function behavioural tests (node)
# --------------------------------------------------------------------------- #
_DEDUPE_PROBE = r"""
import assert from 'node:assert/strict';
// --- normalizeWorkspacePath: canonical form -------------------------------
// Synthetic POSIX-style paths stand in for real ones: the helpers are pure
// string functions, so no filesystem access happens here.
assert.equal(normalizeWorkspacePath('/proj/a/'), '/proj/a',
  'trailing slash must be stripped');
assert.equal(normalizeWorkspacePath('/other/../proj/a'), '/proj/a',
  '.. segments must collapse');
assert.equal(normalizeWorkspacePath('/proj/b//c'), '/proj/b/c',
  'duplicate separators must collapse');
for (const p of ['/x/y/', '/a/../b', '/z/w//', '/q/./r']) {
  assert.equal(normalizeWorkspacePath(normalizeWorkspacePath(p)),
    normalizeWorkspacePath(p), `normalize must be idempotent for ${p}`);
}
// --- dedupeWorkspacePaths: variants collapse, order preserved -------------
assert.deepEqual(
  dedupeWorkspacePaths(['/proj/z', '/proj/y', '/proj/z',
                        '/other/../proj/z']),
  ['/proj/z', '/proj/y'],
  'equivalent paths must collapse to one entry keeping first-seen order');
// Empty / blank entries are dropped.
assert.deepEqual(dedupeWorkspacePaths(['', '   ', '/proj/ok']),
  ['/proj/ok'], 'empty entries must be dropped');
// Duplicate collapse is stable for arbitrary separator spellings
// (full backslash->POSIX conversion is platform policy; identical inputs
// must always collapse to exactly one entry).
assert.equal(dedupeWorkspacePaths(['C:\\p\\a', 'C:\\p\\a']).length, 1,
  'identical backslash paths must collapse to one entry');
const oneBackslash = dedupeWorkspacePaths(['/dir\\sub/']);
assert.equal(oneBackslash.length, 1);
assert.ok(!String(oneBackslash[0]).endsWith('/'),
  'trailing slash removed even with mixed separators');
"""


@requires_node
def test_normalize_and_dedupe_workspace_paths_collapse_variants():
    sessions_src = _read("views/sessions.js")
    norm = _extract_js_function(sessions_src, "normalizeWorkspacePath")
    dedupe = _extract_js_function(sessions_src, "dedupeWorkspacePaths")
    missing = [name for name, found in
               (("normalizeWorkspacePath", norm),
                ("dedupeWorkspacePaths", dedupe)) if found is None]
    assert not missing, (
        "views/sessions.js does not define the required pure helper(s) "
        f"{missing}; the workspace switcher contract needs canonical-path "
        "normalization + dedupe as extractable top-level functions")
    proc = _node_module(norm + "\n" + dedupe + "\n" + _DEDUPE_PROBE)
    assert proc.returncode == 0, (
        f"workspace path helpers violate the canonicalization contract:\n"
        f"{(proc.stderr or proc.stdout)[:3000]}")


# --------------------------------------------------------------------------- #
# B2. Session grouping: behavioural when exported, static markup otherwise
# --------------------------------------------------------------------------- #
_GROUPING_PROBE = r"""
import assert from 'node:assert/strict';
const rows = [
  {session_id: 'sid-parent', title: 'Parent job', pinned: false,
   archived: false, folder_name: '', parent_session_id: '',
   status_badge: ''},
  {session_id: 'sid-child', title: 'Forked child', pinned: false,
   archived: false, folder_name: '', parent_session_id: 'sid-parent',
   status_badge: ''},
  {session_id: 'sid-pin', title: 'Pinned job', pinned: true, archived: false,
   folder_name: 'Work', parent_session_id: '', status_badge: ''},
  {session_id: 'sid-arch', title: 'Archived job', pinned: false,
   archived: true, folder_name: '', parent_session_id: '',
   status_badge: ''},
  {session_id: 'sid-active', title: 'Active job', pinned: false,
   archived: false, folder_name: 'Research', parent_session_id: '',
   status_badge: ''},
];
let out = __HELPER__(rows);
if (out && typeof out.then === 'function') out = await out;
const sids = new Set(rows.map((r) => r.session_id));
const counts = new Map();
function walk(value, key) {
  if (Array.isArray(value)) { value.forEach((v) => walk(v, key)); return; }
  if (value && typeof value === 'object') {
    for (const [k, v] of Object.entries(value)) walk(v, k);
    return;
  }
  if (typeof value === 'string' && sids.has(value)
      && (key === undefined || key === 'session_id')) {
    counts.set(value, (counts.get(value) || 0) + 1);
  }
}
walk(out, undefined);
for (const sid of sids) {
  const seen = counts.get(sid) || 0;
  assert.equal(seen, 1,
    `session ${sid} appears ${seen} times in the grouped result `
    + `(pinned sessions must not duplicate; forks nest, they do not repeat)`);
}
"""


def test_session_grouping_avoids_duplicate_pins_and_nests_forks():
    src = _read("views/sessions.js")
    helper_name = None
    for m in re.finditer(
            r"(?:export\s+)?(?:async\s+)?(?:function\s+|const\s+)"
            r"([A-Za-z_$][\w$]*[Gg]roup[A-Za-z_$\w]*)\s*[=(]", src):
        candidate = m.group(1)
        if _extract_js_function(src, candidate) is not None:
            helper_name = candidate
            break
    if helper_name is not None:
        extracted = _extract_js_function(src, helper_name)
        proc = _node_module(extracted + "\n"
                            + _GROUPING_PROBE.replace("__HELPER__",
                                                      helper_name))
        assert proc.returncode == 0, (
            f"grouping helper {helper_name} violates the no-duplicate/"
            f"nesting contract:\n{(proc.stderr or proc.stdout)[:3000]}")
        return
    # Static fallback: no exported grouping helper detected, so verify the
    # contract-visible markup pieces that prove grouping/nesting shipped.
    tokens = ["data-session-group", "sess-child", "sess-fork",
              "data-parent-id"]
    missing = _missing_subtokens(src, tokens)
    assert not missing, (
        "no exported session-grouping helper found (searched *Group* "
        "declarations) AND the static nesting markers are missing: "
        f"{missing}; export a groupSessionRows-style helper or wire the "
        "sess-child/sess-fork + data-parent-id markup")


def test_unfiled_sentinel_wired_to_backend_constant():
    """Repair-round regression: the unfiled filter sentinel must match the
    backend's ``__unfiled__`` exactly (a typo'd variant silently matches a
    nonexistent literal folder and always returns zero results)."""
    sessions_src = _read("views/sessions.js")
    routes_src = (ROOT / "pedacito" / "gui" / "routes"
                  / "sessions.py").read_text(encoding="utf-8")
    assert "__unfileed__" not in sessions_src, (
        "the typo'd sentinel '__unfileed__' regressed into views/sessions.js")
    declared = re.search(r"UNFILED_KEY\s*=\s*'([^']+)'", sessions_src)
    assert declared, (
        "UNFILED_KEY is no longer declared in views/sessions.js; the "
        "unfiled folder filter needs the constant wired to its option value")
    assert declared.group(1) == "__unfiled__", (
        f"UNFILED_KEY is {declared.group(1)!r}; the backend folder filter "
        "sentinel is '__unfiled__' (routes/sessions.py) — any mismatch makes "
        "the Unfiled quick-filter chip return zero results forever")
    assert '"__unfiled__"' in routes_src, (
        "backend '__unfiled__' sentinel handling moved/changed in "
        "routes/sessions.py; re-check the GUI filter contract")


@requires_node
def test_grouping_deep_chain_and_cycles_terminate():
    """Repair-round regression: deep fork/subagent chains (P > C > D) must
    stay fully nested and parent cycles (A <-> B, self-parents, dangling
    parents) must break without losing or duplicating any session id — and
    the helper must terminate (no infinite render/group loop)."""
    src = _read("views/sessions.js")
    grouped = _extract_js_function(src, "groupSessionRows")
    assert grouped is not None, (
        "groupSessionRows is no longer an extractable top-level function; "
        "keep it self-contained so the cycle/deep-chain contract stays "
        "testable under node")
    # Recursive-renderer depth markers: the DOM carries the nesting level and
    # the child renderer recurses (definition + recursive call site).
    assert "data-nesting-depth" in src, (
        "session rows lost their data-nesting-depth marker; deep chains "
        "(P > C > D) must render every generation")
    assert src.count("renderChildRow(") >= 2 or \
        "MAX_CHILD_NESTING_DEPTH" in src, (
            "renderChildRow no longer shows recursive nesting (expected a "
            "recursive call or a MAX_CHILD_NESTING_DEPTH cap)")
    probe = r"""
import assert from 'node:assert/strict';
const rows = [
  {session_id: 'P', title: 'p', parent_session_id: '', updated_at: 9},
  {session_id: 'C', title: 'c', parent_session_id: 'P', updated_at: 8},
  {session_id: 'D', title: 'd', parent_session_id: 'C', updated_at: 7},
  {session_id: 'A', title: 'a', parent_session_id: 'B', updated_at: 6,
   created_at: 100},
  {session_id: 'B', title: 'b', parent_session_id: 'A', updated_at: 5,
   created_at: 200},
  {session_id: 'E', title: 'e', parent_session_id: 'E', updated_at: 4},
  {session_id: 'F', title: 'f', parent_session_id: 'zz-missing',
   updated_at: 3},
];
const out = __HELPER__(rows);
const sids = new Set(rows.map((r) => r.session_id));
const counts = new Map();
function walk(value, key) {
  if (Array.isArray(value)) { value.forEach((v) => walk(v, undefined)); return; }
  if (value && typeof value === 'object') {
    for (const [k, v] of Object.entries(value)) walk(v, k);
    return;
  }
  if (typeof value === 'string' && sids.has(value)
      && (key === undefined || key === 'session_id')) {
    counts.set(value, (counts.get(value) || 0) + 1);
  }
}
walk(out, undefined);
for (const sid of sids) {
  const seen = counts.get(sid) || 0;
  assert.equal(seen, 1,
    `session ${sid} appears ${seen} times across buckets/nesting `
    + `(every id must render exactly once)`);
}
const top = [...(out.pinned || []), ...(out.active || []),
             ...(out.needs_attention || []), ...(out.archived || [])];
for (const f of (out.folders || [])) top.push(...(f.rows || []));
const topIds = new Set(top.map((r) => r.session_id));
// Deep chain stays nested: C under P, D under C (recursion input intact).
assert.ok((out.childrenByParent.P || []).some((r) => r.session_id === 'C'),
  'deep chain: C must nest under P');
assert.ok((out.childrenByParent.C || []).some((r) => r.session_id === 'D'),
  'deep chain: D must nest under C (generation 3 must not vanish)');
assert.ok(!topIds.has('C') && !topIds.has('D'),
  'deep-chain generations must not leak to top level');
// Mutual cycle: exactly one member promoted to top level, other stays nested.
assert.ok(topIds.has('A') !== topIds.has('B'),
  'cycle A<->B must promote exactly one member to top level');
// Self-parent and dangling-parent rows are top-level, never lost.
assert.ok(topIds.has('E'), 'self-parent row E must render at top level');
assert.ok(topIds.has('F'), 'dangling-parent row F must render at top level');
assert.ok(topIds.has('P'), 'root row P must render at top level');
"""
    try:
        proc = _node_module(grouped + "\n" + probe.replace("__HELPER__",
                                                           "groupSessionRows"),
                            timeout=20)
    except subprocess.TimeoutExpired:
        pytest.fail("groupSessionRows did not terminate within 20 s — a "
                    "parent cycle was not broken (infinite grouping loop)")
    assert proc.returncode == 0, (
        "groupSessionRows violates the deep-chain/cycle contract:\n"
        f"{(proc.stderr or proc.stdout)[:3000]}")


# --------------------------------------------------------------------------- #
# C. Backend integration through the real gui server fixture
# --------------------------------------------------------------------------- #
@pytest.fixture(scope="module")
def seeded_project(tmp_path_factory):
    """One project with 52 sessions across folders/tags/models/branches,
    plus pins, archives, a fork pair, a failed badge and a worktree link."""
    from pedacito import session_store as ss

    root = tmp_path_factory.mktemp("wp9705guiseed")
    store = ss.SessionStore(root)
    ids: list[str] = []
    try:
        for j in range(52):
            rec = store.create_session(
                title=f"WPG{j:02d} organized task title",
                mode="chat",
                git_branch="feature/alpha" if j % 4 == 0 else "main",
                metadata={"model": f"meta-model-{j % 3}"} if j % 7 == 0
                else None)
            ids.append(rec.session_id)
        for j, sid in enumerate(ids):
            if j % 3 == 0:
                store.set_folder(sid, "Work")
            elif j % 3 == 1:
                store.set_folder(sid, "Research")
            if j % 2 == 0:
                store.add_tags(sid, ["urgent"])
            if j % 5 == 0:
                store.add_tags(sid, ["backend"])
            if j % 7 == 0:
                store.add_tags(sid, ["docs"])
            if j in (1, 8):
                store.set_pinned(sid, True)
            if j in (12, 13):
                store.set_archived(sid, True)
            if j == 6:
                store.set_status_badge(sid, "failed")
            if j == 3:
                store.set_parent_session(sid, ids[2])
            if j == 10:
                store.set_worktree(
                    sid, str(root / ".pedacito" / "worktrees" / "guiwt"),
                    status="active")
            store.append_turn(
                sid, "user",
                f"WPGSEED{j:02d} unique searchable body text chunk",
                model="turnmodel-a" if j % 2 else "turnmodel-b")
    finally:
        store.close()
    return SimpleNamespace(root=root, ids=ids)


def _set_root(root: Path):
    gui_core.STATE.root = root


def test_api_sessions_list_and_search_filters_over_http(gui, seeded_project):
    _set_root(seeded_project.root)
    try:
        target = seeded_project.ids[6]
        status, body = gui.get("/api/sessions?q=WPG06")
        assert status == 200 and body.get("ok") is True
        listed = {s["session_id"] for s in body.get("sessions", [])}
        assert target in listed, f"GET /api/sessions?q= missed {target}"

        status, body = gui.get("/api/sessions/search?q=unique&limit=200")
        assert status == 200 and body.get("ok") is True
        hits = body.get("hits", [])
        assert body.get("total", len(hits)) >= 50, (
            f"expected 50+ searchable sessions, got {body.get('total')}")
        assert any(h["session_id"] == target for h in hits)
        first = hits[0]
        for field in ("turn_count", "model", "folder_name", "tags",
                      "status_badge"):
            assert field in first, f"search hit missing {field}"

        ids = seeded_project.ids
        work_expected = {ids[j] for j in range(52) if j % 3 == 0}
        status, body = gui.get(
            "/api/sessions/search?q=unique&folder=Work&limit=200")
        assert status == 200 and body["ok"] is True
        assert {h["session_id"] for h in body["hits"]} <= work_expected
        assert body["hits"], "folder=Work filter returned nothing"

        status, body = gui.get("/api/sessions/search?q=unique&tag=urgent"
                               "&limit=200")
        assert status == 200
        assert body["hits"]
        assert all("urgent" in h["tags"] for h in body["hits"])

        status, body = gui.get("/api/sessions/search?q=unique"
                               "&model=turnmodel-a&limit=200")
        assert status == 200
        assert body["hits"]
        # append_turn seeded turnmodel-a on odd-index sessions only.
        assert all(h["session_id"] in {ids[j] for j in range(52)
                                       if j % 2} for h in body["hits"])

        status, body = gui.get("/api/sessions/search?q=unique"
                               "&branch=feature/alpha&limit=200")
        assert status == 200
        assert body["hits"]
        assert all(h["git_branch"] == "feature/alpha" for h in body["hits"])

        status, body = gui.get("/api/sessions/search?q=unique"
                               "&archived=only&limit=200")
        assert status == 200
        archived_ids = {ids[12], ids[13]}
        hit_ids = {h["session_id"] for h in body["hits"]}
        assert hit_ids and hit_ids <= archived_ids
    finally:
        gui_core.STATE.root = None


def test_api_folders_crud_and_bulk_archive_over_http(gui, seeded_project):
    from pedacito import session_store as ss

    _set_root(seeded_project.root)
    try:
        mover = seeded_project.ids[0]
        status, body = gui.post("/api/sessions/folders",
                                {"action": "create", "name": "Ops"})
        assert status == 200 and body.get("ok") is True
        status, body = gui.post(f"/api/sessions/{mover}/folder",
                                {"folder": "Ops"})
        assert status == 200 and body.get("ok") is True
        status, body = gui.get("/api/sessions/folders")
        assert status == 200 and body.get("ok") is True
        counts = {f["name"]: f["count"] for f in body.get("folders", [])}
        assert counts.get("Ops") == 1, f"folder counts wrong: {counts}"

        bulk_ids = [seeded_project.ids[20], seeded_project.ids[21]]
        status, body = gui.post("/api/sessions/bulk",
                                {"action": "archive",
                                 "session_ids": bulk_ids})
        assert status == 200 and body.get("ok") is True
        with ss.SessionStore(seeded_project.root, read_only=True) as store:
            for sid in bulk_ids:
                rec = store.get_session(sid)
                assert rec is not None and rec.archived is True, (
                    f"bulk archive did not persist for {sid}")
    finally:
        gui_core.STATE.root = None


def test_api_search_latency_median_under_100ms(gui, seeded_project):
    _set_root(seeded_project.root)
    try:
        # Warm-up: connection reuse, store/page caches, FTS prepared stmts.
        # Whole-token queries only: FTS5 tokenizes "WPGSEEDnn" as one word.
        for q in ("WPGSEED00", "WPGSEED26", "WPGSEED51"):
            status, body = gui.get(
                f"/api/sessions/search?q={q}&limit=200")
            assert status == 200 and body.get("ok") is True
            assert body.get("hits"), f"warm-up {q} found nothing"
        samples: list[float] = []
        for _ in range(3):
            start = time.perf_counter()
            status, body = gui.get(
                "/api/sessions/search?q=WPGSEED07&limit=200")
            elapsed = time.perf_counter() - start
            assert status == 200 and body.get("hits"), "warm search empty"
            samples.append(elapsed)
        median = statistics.median(samples)
        worst = max(samples)
        assert median < 0.100, (
            f"median /api/sessions/search wall time {median * 1000:.1f} ms "
            f">= 100 ms on 50+ sessions (samples "
            f"{[round(s * 1000, 1) for s in samples]} ms)")
        print(f"[wp9705b] search latency median={median * 1000:.1f} ms "
              f"max={worst * 1000:.1f} ms over {len(samples)} calls")
    finally:
        gui_core.STATE.root = None


def test_api_worktrees_and_checkpoints_smoke_not_500(gui, tmp_path):
    fresh = tmp_path / "non-git-project"
    fresh.mkdir()
    _set_root(fresh)
    try:
        status, body = gui.get("/api/worktrees")
        assert status != 500, f"/api/worktrees crashed: {body}"
        assert isinstance(body, dict) and "ok" in body, body
        if status == 200:
            assert body.get("worktrees") == [], "fresh project has worktrees?"
        status, body = gui.get("/api/git/status")
        assert status == 200 and body.get("ok") is True
        assert body.get("not_git") is True or body.get("is_git") is False

        status, created = gui.post("/api/checkpoints/create",
                                   {"label": "smoke checkpoint"})
        assert status != 500, f"/api/checkpoints/create crashed: {created}"
        status, body = gui.get("/api/checkpoints")
        assert status != 500, f"/api/checkpoints crashed: {body}"
        if status == 200:
            assert body.get("ok") is True
            assert isinstance(body.get("checkpoints"), list)
            if created.get("ok") is True:
                assert body.get("count", len(body["checkpoints"])) >= 1
    finally:
        gui_core.STATE.root = None


# --------------------------------------------------------------------------- #
# D. Real-browser layout sweep (skips cleanly without playwright/chromium)
# --------------------------------------------------------------------------- #
def test_browser_zero_horizontal_overflow_and_sidebar(gui):
    sync_api = pytest.importorskip(
        "playwright.sync_api",
        reason="playwright is not installed; layout sweep skipped")
    url = f"http://127.0.0.1:{gui.port}/"
    try:
        browser = sync_api.chromium.launch(headless=True)
    except Exception as exc:  # chromium binary missing / sandbox blocked
        pytest.skip(f"chromium unavailable for layout sweep: {exc}")
    try:
        page = browser.new_page()
        problems: list[str] = []
        for width, height in VIEWPORTS:
            page.set_viewport_size({"width": width, "height": height})
            page.goto(url, wait_until="domcontentloaded")
            page.wait_for_timeout(400)  # let boot scripts paint the shell
            scroll_w = page.evaluate("document.documentElement.scrollWidth")
            inner_w = page.evaluate("window.innerWidth")
            if scroll_w > inner_w + 1:
                problems.append(
                    f"{width}x{height}: scrollWidth {scroll_w} > "
                    f"viewport {inner_w}")
        assert not problems, (
            "horizontal overflow detected:\n" + "\n".join(problems))

        # Sidebar exists and can be opened at mobile portrait width.
        page.set_viewport_size({"width": 375, "height": 812})
        page.goto(url, wait_until="domcontentloaded")
        page.wait_for_timeout(400)
        toggle = page.locator("#sessionsToggle")
        if toggle.count():
            toggle.first.click()
            page.wait_for_timeout(200)
        candidates = ("#sidebar", ".sidebar", "#sessionArea", "aside")
        found = [sel for sel in candidates if page.locator(sel).count()]
        assert found, (
            "no sidebar element among " + ", ".join(candidates)
            + " at 375x812")
        visible = any(page.locator(sel).first.is_visible() for sel in found)
        assert visible, "sidebar not visible after opening at 375x812"
    finally:
        browser.close()


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
