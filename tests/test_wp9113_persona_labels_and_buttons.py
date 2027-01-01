"""WP-9113: Persona pack button replacements + theme-aware button contrast & .sess-status CSS."""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import personas as personas_mod

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "pedacito" / "gui" / "static"


def _read_static(rel: str) -> str:
    return (STATIC / rel).read_text(encoding="utf-8")


# --------------------------------------------------------------------------- #
# 1. Static ES-module contracts for persona button replacements               #
# --------------------------------------------------------------------------- #

def test_stop_button_persona_label_and_title_wiring():
    ws_js = _read_static("views/workspace.js")
    app_js = _read_static("app.js")
    chat_js = _read_static("views/chat.js")
    plan_js = _read_static("views/plan.js")

    # workspace.js: active Stop uses persona 'cancel' slot, while Stopping/Force stop stay explicit
    assert "PDC.personaLabel('cancel', PDC.t('gui.stop', null, 'Stop'))" in ws_js
    assert "PDC.t('gui.force_stop', null, 'Force stop')" in ws_js
    assert "PDC.t('gui.stopping', null, 'Stopping\\u2026')" in ws_js
    assert "function stopButtonTitle(j, forceReady)" in ws_js
    assert "PDC.picardTitle(PDC.t('gui.stop', null, 'Stop'))" in ws_js
    assert "stopButtonTitle," in ws_js

    # LiveStreamDrawer wires stopButtonTitle onto #liveStopBtn
    assert "const stopTitle = stopButtonTitle(j, forceStopReady);" in ws_js
    assert "title=${stopTitle || null}" in ws_js

    # app.js imports and re-exports stopButtonTitle
    assert "stopButtonLabel, stopButtonTitle," in app_js

    # chat.js imports stopButtonTitle and wires it onto #sendBtn when j is active,
    # keeping Bug #1 reactive preflightBusy intact
    assert "stopButtonTitle" in chat_js
    assert "jChat ? stopButtonTitle(jChat, forceStopReady)" in chat_js
    assert "const preflightBusy = !jChat && !!S.ui.preflightBusy;" in chat_js
    assert "const usePicard = !jChat && !preflightBusy;" in chat_js

    # plan.js wires stopButtonTitle onto both #activityStopBtn and #planStopBtn
    assert "stopButtonTitle" in plan_js
    assert plan_js.count("const stopTitle = stopButtonTitle(j, forceStopReady);") == 2
    assert 'id="activityStopBtn"' in plan_js
    assert 'id="planStopBtn"' in plan_js
    assert plan_js.count("title=${stopTitle || null}") >= 2


def test_confirm_approve_plan_and_cancel_persona_wiring():
    app_js = _read_static("app.js")
    campaign_js = _read_static("views/campaign.js")
    review_js = _read_static("views/review.js")
    agents_js = _read_static("views/agents.js")
    providers_js = _read_static("views/settings_providers.js")

    # PDC.confirm prefers 'confirm' slot for non-danger / generic confirms, keeping semantic title
    assert "PDC.personaLabel('confirm', '') || PDC.picardText(semLabel)" in app_js
    assert "title: PDC.picardTitle(semLabel) || null" in app_js

    # settings_providers.js promptSecret prefers 'confirm' slot with semantic title
    assert "PDC.personaLabel('confirm', '')" in providers_js
    assert "PDC.personaLabel('cancel', 'Cancel')" in providers_js

    # campaign.js Approve Plan uses 'approve_plan' slot with semantic title and cache key
    assert "PDC.personaLabel('approve_plan', '')" in campaign_js
    assert "PDC.picardTitle(approveSem)" in campaign_js
    assert "title: approveTitle" in campaign_js

    # review.js modal Cancel buttons use 'cancel' slot with semantic tooltip
    assert "PDC.personaLabel('cancel', cancelSem)" in review_js
    assert "PDC.picardTitle(cancelSem)" in review_js

    # agents.js Cancel buttons use 'cancel' slot with semantic tooltip
    assert "PDC.personaLabel('cancel', PDC.t('gui.agents.cancel', null, 'Cancel'))" in agents_js
    assert "PDC.picardTitle(PDC.t('gui.agents.cancel', null, 'Cancel')" in agents_js


def test_modified_js_files_pass_node_syntax_check():
    js_files = (
        "app.js",
        "views/workspace.js",
        "views/chat.js",
        "views/campaign.js",
        "views/review.js",
        "views/agents.js",
        "views/settings_providers.js",
        "views/plan.js",
    )
    for rel in js_files:
        res = subprocess.run(
            ["node", "--check", str(STATIC / rel)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        assert res.returncode == 0, f"node --check failed for {rel}: {res.stderr}"


# --------------------------------------------------------------------------- #
# 2. Runtime evaluation of JS persona helpers across all 5 packs + default    #
# --------------------------------------------------------------------------- #

def _extract_js_function(src: str, name: str) -> str:
    m = re.search(rf"function {re.escape(name)}\s*\([^)]*\)\s*\{{", src)
    assert m, f"function {name} not found"
    start = m.start()
    depth = 0
    for idx in range(m.end() - 1, len(src)):
        ch = src[idx]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return src[start : idx + 1]
    raise AssertionError(f"unterminated function {name}")


def test_runtime_persona_helpers_across_all_five_packs_and_default():
    app_js = _read_static("app.js")
    ws_js = _read_static("views/workspace.js")

    # Extract PDC.personaLabel, PDC.isPicardMode, PDC.picardText, PDC.picardTitle from app.js
    m_helpers = re.search(
        r"// Stylistic Persona Pack labels\n(.*?)\n\n// ---",
        app_js,
        re.S,
    )
    assert m_helpers, "Could not locate persona helper block in app.js"
    persona_block = m_helpers.group(1)

    stop_label_fn = _extract_js_function(ws_js, "stopButtonLabel")
    stop_title_fn = _extract_js_function(ws_js, "stopButtonTitle")

    # Extract PDC.confirm body
    m_confirm = re.search(
        r"const GENERIC_PERSONA_LABELS = .*?;",
        app_js,
    )
    assert m_confirm
    m_confirm_fn = re.search(
        r"PDC\.confirm = \(text, okLabel, danger\) => .*?\n\}\);",
        app_js,
        re.S,
    )
    assert m_confirm_fn

    packs_en = {
        p["id"]: p for p in personas_mod.list_persona_packs(lang="en", include_user=False)
    }
    cases = [{"id": "default", "picard_mode": False, "labels": {}}]
    for pid in personas_mod.BUNDLED_PACK_IDS:
        cases.append({
            "id": pid,
            "picard_mode": pid == "the_captain",
            "labels": packs_en[pid]["labels"],
        })

    script = f"""
const CASES = {json.dumps(cases)};
const S = {{ status: {{}} }};
const PDC = {{
  t: (_k, _v, fb) => fb,
  modal: (_title, _body, buttons) => {{ PDC._lastButtons = buttons; }},
}};
const h = (_tag, props) => props;
{persona_block}
{m_confirm.group(0)}
{m_confirm_fn.group(0)}
{stop_label_fn}
{stop_title_fn}

const out = {{}};
for (const c of CASES) {{
  S.status = {{
    persona_pack: c.id,
    picard_mode: c.picard_mode,
    persona_labels: c.labels,
  }};
  PDC.confirm('Apply?', 'Apply it', false);
  const nonDangerBtns = PDC._lastButtons;
  PDC.confirm('Delete key?', 'Delete', true);
  const dangerDeleteBtns = PDC._lastButtons;
  PDC.confirm('Really?', 'Confirm', true);
  const dangerGenericBtns = PDC._lastButtons;
  out[c.id] = {{
    stopActiveLabel: stopButtonLabel({{ id: 1, cancelled: false }}, false),
    stopActiveTitle: stopButtonTitle({{ id: 1, cancelled: false }}, false),
    stoppingLabel: stopButtonLabel({{ id: 1, cancelled: true }}, false),
    stoppingTitle: stopButtonTitle({{ id: 1, cancelled: true }}, false),
    forceStopLabel: stopButtonLabel({{ id: 1, cancelled: true }}, true),
    forceStopTitle: stopButtonTitle({{ id: 1, cancelled: true }}, true),
    confirmCancel: nonDangerBtns[0].label,
    confirmCancelTitle: nonDangerBtns[0].title,
    confirmOk: nonDangerBtns[1].label,
    confirmOkTitle: nonDangerBtns[1].title,
    dangerDeleteOk: dangerDeleteBtns[1].label,
    dangerGenericOk: dangerGenericBtns[1].label,
    approvePlan: PDC.personaLabel('approve_plan', '') || 'Approve Plan',
    approvePlanTitle: PDC.picardTitle('Approve Plan') || null,
  }};
}}
process.stdout.write(JSON.stringify(out));
"""
    res = subprocess.run(
        ["node", "-e", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    results = json.loads(res.stdout)

    # Default pack: standard labels, no redundant persona tooltips
    d = results["default"]
    assert d["stopActiveLabel"] == "Stop"
    assert d["stopActiveTitle"] == ""
    assert d["stoppingLabel"] == "Stopping\u2026"
    assert d["forceStopLabel"] == "Force stop"
    assert d["confirmCancel"] == "Cancel"
    assert d["confirmOk"] == "Apply it"
    assert d["dangerDeleteOk"] == "Delete"
    assert d["approvePlan"] == "Approve Plan"
    assert d["approvePlanTitle"] is None

    expected_packs = {
        "the_captain": ("Stand down", "Engage", "Make It So"),
        "the_maverick": ("Abort maneuver", "Send It", "Full Ahead"),
        "the_fixer": ("Revert ledger", "Lock It In", "Sign Off"),
        "the_atelier": ("Scrap the sketch", "Shape It", "Commit to Canvas"),
        "the_alchemist": ("Seal the flask", "Transmute", "Begin Experiment"),
    }
    for pid, (exp_cancel, exp_confirm, exp_approve) in expected_packs.items():
        r = results[pid]
        # Active stop uses persona cancel slot; tooltip preserves semantic "Stop"
        assert r["stopActiveLabel"] == exp_cancel, pid
        assert r["stopActiveTitle"] == "Stop", pid
        # Cancelled states ALWAYS stay explicit for safety
        assert r["stoppingLabel"] == "Stopping\u2026", pid
        assert r["stoppingTitle"] == "", pid
        assert r["forceStopLabel"] == "Force stop", pid
        assert r["forceStopTitle"] == "", pid
        # Confirm dialog uses 'confirm' slot + semantic tooltips; destructive Delete stays explicit
        assert r["confirmCancel"] == exp_cancel, pid
        assert r["confirmCancelTitle"] == "Cancel", pid
        assert r["confirmOk"] == exp_confirm, pid
        assert r["confirmOkTitle"] == "Apply it", pid
        assert r["dangerDeleteOk"] == "Delete", pid
        assert r["dangerGenericOk"] == exp_confirm, pid
        # Approve plan uses 'approve_plan' slot + semantic tooltip
        assert r["approvePlan"] == exp_approve, pid
        assert r["approvePlanTitle"] == "Approve Plan", pid


# --------------------------------------------------------------------------- #
# 3. Theme-aware button contrast CSS & .sess-status rules                     #
# --------------------------------------------------------------------------- #

def test_app_css_theme_aware_button_contrast_and_high_contrast_guards():
    css = _read_static("app.css")

    # Line count budget stays well under 1000 LOC
    assert len(css.splitlines()) < 1000

    # Option A (Crisp Elevated Surface) rules for dark & light themes (token-backed)
    assert "background: var(--btn-bg, color-mix(in srgb, #ffffff 7%, var(--surface-alt)));" in css
    assert "border-color: var(--btn-border, var(--control-border, var(--border)));" in css
    assert "button:hover:not(:disabled)" in css
    assert "background: var(--btn-hover, var(--hover-bg, var(--accent-soft)));" in css
    assert "button:active:not(:disabled)" in css
    assert "@media (prefers-reduced-motion: no-preference)" in css

    # Light-scheme crisp elevated surface rules + ghost, primary, danger & chips
    assert 'html[data-scheme="light"]' in css
    assert "background: var(--btn-bg, var(--surface));" in css
    assert "button.ghost:hover:not(:disabled)" in css
    assert "button.primary:hover:not(:disabled)" in css
    assert "button.danger:hover:not(:disabled)" in css
    assert "#subagentsChip" in css

    # Specialized borderless / tab buttons stay free of box-shadow chrome
    for sel in (
        ".lang-switch .lang-btn",
        ".sess-tab-main",
        ".sess-tab-close",
        ".fv-n-btn",
        "#wsTabs button",
    ):
        assert sel in css, f"Missing borderless button guard for {sel}"

    # High-contrast themes preserve AAA solid contrast & zero shadow
    assert 'html[data-theme="high_contrast_dark"]' in css
    assert 'html[data-theme="high_contrast_light"]' in css


def test_app_css_sess_status_indicator_styles():
    css = _read_static("app.css")

    assert ".sess-status {" in css
    assert "display: inline-flex;" in css
    assert "width: 14px; height: 14px;" in css
    assert "font-size: 11px; line-height: 1;" in css
    assert "user-select: none;" in css

    expected_states = (
        (".sess-status.st-running", "var(--accent)"),
        (".sess-status.st-waiting_subagent", "var(--info, var(--accent))"),
        (".sess-status.st-waiting", "var(--warning)"),
        (".sess-status.st-done", "var(--success)"),
        (".sess-status.st-stopped", "var(--warning)"),
        (".sess-status.st-failed", "var(--danger)"),
        (".sess-status.st-idle", "var(--muted)"),
    )
    for selector, token in expected_states:
        assert selector in css, f"Missing {selector} in app.css"
        idx = css.index(selector)
        snippet = css[idx : idx + 120]
        assert token in snippet, f"{selector} should reference {token}"
