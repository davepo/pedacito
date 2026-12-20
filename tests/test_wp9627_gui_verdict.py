"""WP-9627 GUI verdict rendering and seven-locale catalogue parity."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
VIEW = ROOT / "pedacito" / "gui" / "static" / "views" / "campaign.js"
LOCALES = ROOT / "pedacito" / "locales"
CODES = ("en", "es", "zh", "pt-br", "de", "ja", "fr")
PLACEHOLDER = re.compile(r"\{([^{}]+)\}")
VERDICT_KEYS = {
    "gui.campaign.verdict_title",
    "gui.campaign.verdict_missing",
    "gui.campaign.verdict_unknown",
    "gui.campaign.verdict_exit_code",
    "gui.campaign.verdict_authoritative",
    "gui.campaign.verdict_legacy",
    "gui.campaign.verdict_legacy_short",
    "gui.campaign.verdict_store_error",
    "gui.campaign.verdict_reason",
    "gui.campaign.verdict_evidence",
    "gui.campaign.verdict_revision",
    "gui.campaign.verdict_reasons",
    "gui.campaign.verdict_work_packages",
    "gui.campaign.verdict_underlying_failures",
    "gui.campaign.verdict_stop_reasons",
    "gui.campaign.verdict_state_verified",
    "gui.campaign.verdict_state_partially_verified",
    "gui.campaign.verdict_state_implemented",
    "gui.campaign.verdict_state_blocked",
    "gui.campaign.verdict_state_budget_exhausted",
    "gui.campaign.verdict_state_failed",
}


def _catalog(code: str) -> dict[str, str]:
    return json.loads((LOCALES / f"{code}.json").read_text(encoding="utf-8"))


def test_verdict_locale_keys_and_placeholders_have_seven_way_parity():
    catalogs = {code: _catalog(code) for code in CODES}
    english_keys = set(catalogs["en"])
    for code, catalog in catalogs.items():
        assert set(catalog) == english_keys, code
        assert VERDICT_KEYS <= set(catalog), code
        for key in VERDICT_KEYS:
            expected = set(PLACEHOLDER.findall(catalogs["en"][key]))
            assert set(PLACEHOLDER.findall(catalog[key])) == expected, (code, key)
            assert catalog[key].strip(), (code, key)


def test_campaign_view_wires_detail_picker_and_safe_verdict_rendering():
    source = VIEW.read_text(encoding="utf-8")
    assert "verdictPanel(d.verdict)" in source
    assert "c.verdict && typeof c.verdict === 'object'" in source
    assert "v.underlying_failures" in source
    assert "v.stop_reasons" in source
    assert "row.reasons" in source and "row.evidence" in source
    assert "innerHTML" not in source and "outerHTML" not in source
    for state in (
        "Verified", "Partially verified", "Implemented", "Blocked",
        "Budget exhausted", "Failed",
    ):
        assert f"'{state}'" in source


NODE_RENDER_TEST = r"""
const assert = require('assert');
const fs = require('fs');
const vm = require('vm');
let source = fs.readFileSync(process.argv[1], 'utf8');
const originalImport = "import { PDC, setPromptDraft, setView } from '../app.js';";
assert(source.includes(originalImport));
source = source.replace(originalImport,
  'const PDC = globalThis.PDC; const setPromptDraft = () => {}; const setView = () => {};');
const usageImport = "import { knownCost, usageDom } from './usage.js';";
assert(source.includes(usageImport));
source = source.replace(usageImport,
  'const knownCost = () => "unknown"; const usageDom = () => null;');
source = source.replace('export function CampaignCockpit', 'function CampaignCockpit');
source += '\nglobalThis.api = { verdictPanel, verdictTone, verdictLabel, isLegacyVerdict, isStoreErrorVerdict, verdictProvenance, pickerOptionLabel };';
function h(tag, props, ...children) {
  return { tag, props: props || {}, children: children.flat(Infinity)
    .filter((child) => child != null && child !== false) };
}
const context = {
  PDC: {
    h,
    t: (key, vars, fallback) => {
      let text = String(fallback == null ? key : fallback);
      Object.keys(vars || {}).forEach((name) => {
        text = text.split('{' + name + '}').join(String(vars[name]));
      });
      return text;
    },
  },
};
context.globalThis = context;
vm.createContext(context);
vm.runInContext(source, context);
const api = context.api;
function textOf(node) {
  if (node == null || node === false) return '';
  if (typeof node !== 'object') return String(node);
  const own = node.props.text == null ? '' : String(node.props.text);
  return own + ' ' + node.children.map(textOf).join(' ');
}
function assertText(node, expected) {
  assert(textOf(node).includes(expected), expected + '\n' + textOf(node));
}
function inspect(node) {
  if (!node || typeof node !== 'object') return;
  assert(!Object.prototype.hasOwnProperty.call(node.props, 'innerHTML'));
  assert(!Object.prototype.hasOwnProperty.call(node.props, 'outerHTML'));
  node.children.forEach(inspect);
}
const states = [
  ['Verified', 0], ['Partially verified', 2], ['Implemented', 3],
  ['Blocked', 4], ['Budget exhausted', 5], ['Failed', 1],
];
states.forEach(([state, exitCode]) => {
  const verified = state === 'Verified';
  const row = { wp_id: 'WP-1', state, exit_code: exitCode, verified,
    evidence: 'verdict-store', revision: 'rev-1', reasons: ['reason ' + state] };
  const payload = { state, exit_code: exitCode, verified, reason: 'overall ' + state,
    authoritative: true, work_packages: [row] };
  const panel = api.verdictPanel(payload);
  assertText(panel, state);
  assertText(panel, 'Exit code: ' + exitCode);
  assertText(panel, 'overall ' + state);
  assertText(panel, 'Evidence: verdict-store');
  assertText(panel, 'Revision: rev-1');
  assertText(panel, 'reason ' + state);
  assert.strictEqual(api.isLegacyVerdict(payload), false);
  inspect(panel);
});
const current = { state: 'Verified', verified: true, work_packages: [
  { wp_id: 'WP-1', state: 'Verified', verified: true, evidence: 'verdict-store' },
] };
assert.strictEqual(api.isLegacyVerdict(current), false);
assert.strictEqual(api.verdictTone(current), 'success');
const legacy = { state: 'Verified', verified: false, reason: 'legacy journal',
  work_packages: [{ wp_id: 'WP-old', state: 'Verified', verified: false,
    evidence: 'legacy-status', reasons: ['no independent evidence'] }] };
const legacyPanel = api.verdictPanel(legacy);
assert.strictEqual(api.isLegacyVerdict(legacy), true);
assert.strictEqual(api.verdictTone(legacy), 'warning');
assert(legacyPanel.props.class.includes('warning'));
assert(!legacyPanel.props.class.includes('success'));
assertText(legacyPanel, 'Legacy / unverified');
assertText(legacyPanel, 'no independent evidence');
const contradictory = Object.assign({}, current, { authoritative: true,
  work_packages: [{ state: 'Verified', evidence: 'legacy-status' }] });
assert.strictEqual(api.isLegacyVerdict(contradictory), true);
const missing = api.verdictPanel(null);
assert.strictEqual(missing.props['data-verdict-state'], 'missing');
assert(missing.props.class.includes('warning'));
assertText(missing, 'No completion verdict was supplied');
const optional = api.verdictPanel({ state: 'Implemented', verified: false,
  authoritative: true, work_packages: [{ wp_id: 'WP-1', state: 'Implemented',
    evidence: 'verdict-store', reasons: [] }] });
assertText(optional, 'Implemented');
assert(!textOf(optional).includes('Underlying failures'));
assert(!textOf(optional).includes('Stop reasons'));
const hostile = '<img src=x onerror=alert(1)>';
const script = '<script>alert(1)</script>';
const detailed = api.verdictPanel({ state: 'Failed', exit_code: 1, verified: false,
  authoritative: true, reason: hostile,
  underlying_failures: [{ task_id: 'WP-1', code: 'failed', detail: script }],
  stop_reasons: ['stop ' + hostile],
  work_packages: [{ wp_id: 'WP-1', state: 'Failed', verified: false,
    evidence: 'verdict-store', reasons: [hostile] }] });
assertText(detailed, 'Underlying failures');
assertText(detailed, script);
assertText(detailed, 'Stop reasons');
assertText(detailed, 'stop ' + hostile);
assertText(detailed, hostile);
inspect(detailed);
console.log('campaign verdict rendering OK');
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node is unavailable")
def test_verdict_rendering_logic_is_deterministic_and_fail_closed():
    result = subprocess.run(
        [shutil.which("node"), "-e", NODE_RENDER_TEST, str(VIEW)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "campaign verdict rendering OK" in result.stdout


NODE_REAL_PAYLOAD_TEST = r"""
const assert = require('assert');
const fs = require('fs');
const vm = require('vm');
let source = fs.readFileSync(process.argv[1], 'utf8');
const fixture = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
const originalImport = "import { PDC, setPromptDraft, setView } from '../app.js';";
assert(source.includes(originalImport));
source = source.replace(originalImport,
  'const PDC = globalThis.PDC; const setPromptDraft = () => {}; const setView = () => {};');
const usageImport = "import { knownCost, usageDom } from './usage.js';";
assert(source.includes(usageImport));
source = source.replace(usageImport,
  'const knownCost = () => "unknown"; const usageDom = () => null;');
source = source.replace('export function CampaignCockpit', 'function CampaignCockpit');
source += '\nglobalThis.api = { verdictPanel, verdictTone, verdictLabel, isLegacyVerdict, isStoreErrorVerdict, verdictProvenance, pickerOptionLabel };';
function h(tag, props, ...children) {
  return { tag, props: props || {}, children: children.flat(Infinity)
    .filter((child) => child != null && child !== false) };
}
const context = {
  PDC: {
    h,
    t: (key, vars, fallback) => {
      let text = String(fallback == null ? key : fallback);
      Object.keys(vars || {}).forEach((name) => {
        text = text.split('{' + name + '}').join(String(vars[name]));
      });
      return text;
    },
  },
};
context.globalThis = context;
vm.createContext(context);
vm.runInContext(source, context);
const api = context.api;
function textOf(node) {
  if (node == null || node === false) return '';
  if (typeof node !== 'object') return String(node);
  const own = node.props.text == null ? '' : String(node.props.text);
  return own + ' ' + node.children.map(textOf).join(' ');
}

const byId = {};
(fixture.list.campaigns || []).forEach((c) => { byId[c.campaign_id] = c; });

// 1. Authoritative Verified campaign from real list_payload + detail_payload
const verifiedList = byId[fixture.ids.verified];
assert(verifiedList && verifiedList.verdict, 'verified list entry missing');
assert.strictEqual(verifiedList.verdict.state, 'Verified');
assert.strictEqual(verifiedList.verdict.authoritative, true);
assert.strictEqual(api.isLegacyVerdict(verifiedList.verdict), false);
assert.strictEqual(api.isStoreErrorVerdict(verifiedList.verdict), false);
assert.strictEqual(api.verdictProvenance(verifiedList.verdict), 'authoritative');
const verifiedOption = api.pickerOptionLabel(verifiedList);
assert(verifiedOption.includes('Verified'), verifiedOption);
assert(!verifiedOption.includes('(unverified)'), verifiedOption);

const verifiedDetail = fixture.details.verified.verdict;
const verifiedPanel = api.verdictPanel(verifiedDetail);
const verifiedText = textOf(verifiedPanel);
assert.strictEqual(verifiedPanel.props['data-verdict-provenance'], 'authoritative');
assert(verifiedPanel.props.class.includes('success'));
assert(verifiedText.includes('Authoritative independent evidence'), verifiedText);
// Reason must not be rendered twice when reasons === [reason].
const reasonCount = verifiedText.split(verifiedDetail.reason).length - 1;
assert.strictEqual(reasonCount, 1, 'duplicate reason rendered: ' + verifiedText);

// 2. Legacy campaign (no verdict store) stays unverified in picker + detail
const legacyList = byId[fixture.ids.legacy];
assert(legacyList && legacyList.verdict, 'legacy list entry missing');
assert.strictEqual(legacyList.verdict.authoritative, false);
assert.strictEqual(api.isLegacyVerdict(legacyList.verdict), true);
const legacyOption = api.pickerOptionLabel(legacyList);
assert(legacyOption.includes('(unverified)'), legacyOption);

const legacyDetail = fixture.details.legacy.verdict;
const legacyPanel = api.verdictPanel(legacyDetail);
const legacyText = textOf(legacyPanel);
assert.strictEqual(legacyPanel.props['data-verdict-provenance'], 'legacy');
assert(!legacyPanel.props.class.includes('success'));
assert(legacyText.includes('Legacy / unverified'), legacyText);
assert(!legacyText.includes('Authoritative independent evidence'), legacyText);

// 3. Corrupt store and symlink store render explicit store-error warning, NEVER authoritative
['corrupt', 'symlink'].forEach((kind) => {
  const listEntry = byId[fixture.ids[kind]];
  assert(listEntry && listEntry.verdict, kind + ' list entry missing');
  assert.strictEqual(listEntry.verdict.state, 'Failed');
  assert.strictEqual(listEntry.verdict.authoritative, false);
  assert.strictEqual(api.isStoreErrorVerdict(listEntry.verdict), true);
  assert.strictEqual(api.verdictProvenance(listEntry.verdict), 'store-error');
  const optionText = api.pickerOptionLabel(listEntry);
  assert(optionText.includes('Failed'), optionText);
  assert(optionText.includes('(unverified)'), optionText);

  const detailVerdict = fixture.details[kind].verdict;
  const panel = api.verdictPanel(detailVerdict);
  const panelText = textOf(panel);
  assert.strictEqual(panel.props['data-verdict-provenance'], 'store-error');
  assert(panel.props.class.includes('error'), panel.props.class);
  assert(!panel.props.class.includes('success'), panel.props.class);
  assert(panelText.includes('Verdict store error'), panelText);
  assert(!panelText.includes('Authoritative independent evidence'), panelText);
});

// 4. Defensive: even a store-error payload missing authoritative=false fails closed
const bareStoreError = {
  state: 'Failed', exit_code: 1, verified: false,
  store_error: 'StoreCorruptError: bad json',
  work_packages: [{ wp_id: 'WP-1', state: 'Failed', evidence: 'verdict-store-error' }],
};
const barePanel = api.verdictPanel(bareStoreError);
assert.strictEqual(barePanel.props['data-verdict-provenance'], 'store-error');
assert(textOf(barePanel).includes('Verdict store error'));
assert(!textOf(barePanel).includes('Authoritative independent evidence'));

console.log('real cockpit payload rendering OK');
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node is unavailable")
def test_real_cockpit_payloads_verified_legacy_corrupt_render_in_campaign_js(
        tmp_path):
    import os
    from pedacito import campaign_cockpit as cockpit
    from pedacito.campaign_journal import load_campaign_journal

    (tmp_path / "src").mkdir(parents=True, exist_ok=True)
    (tmp_path / "src" / "app.py").write_text("value = 1\n", encoding="utf-8")

    # 1. Verified campaign with authoritative verdict-store evidence
    p_ver = cockpit.plan_campaign_action(
        tmp_path, "Verified campaign",
        [{"wp_id": "WP-1", "title": "Ship feature", "target_files": ["src/app.py"]}],
        use_worktrees=False)
    cid_ver = p_ver["campaign_id"]
    cockpit.approve_campaign(tmp_path, cid_ver)
    store = cockpit.verdict_store(tmp_path, cid_ver)
    store.create_task(
        "WP-1", objective="Ship feature",
        requirements=[{"id": "R1", "text": "Ship feature", "mandatory": True}],
        checks=[{"id": "campaign-verify", "requirement_ids": ["R1"],
                 "command": "python -m pytest -q", "files": ["src/app.py"],
                 "protected": True}],
        revision="rev-1", changed_files=["src/app.py"])
    store.record_check_result("WP-1", "campaign-verify", exit_code=0,
                              output="1 passed", covered_requirement_ids=["R1"])
    j_ver = load_campaign_journal(tmp_path, cid_ver)
    j_ver.status = "completed"
    j_ver.wp_records["WP-1"]["status"] = "applied"
    j_ver.save()

    # 2. Legacy campaign with journal-only 'verified' status (no store)
    p_leg = cockpit.plan_campaign_action(
        tmp_path, "Legacy campaign",
        [{"wp_id": "WP-1", "title": "Old task"}], use_worktrees=False)
    cid_leg = p_leg["campaign_id"]
    j_leg = load_campaign_journal(tmp_path, cid_leg)
    j_leg.status = "completed"
    j_leg.wp_records["WP-1"]["status"] = "verified"
    j_leg.save()

    # 3. Corrupt JSON verdict store campaign
    p_cor = cockpit.plan_campaign_action(
        tmp_path, "Corrupt store campaign",
        [{"wp_id": "WP-1", "title": "Broken store"}], use_worktrees=False)
    cid_cor = p_cor["campaign_id"]
    cor_path = cockpit.verdict_store_path(tmp_path, cid_cor)
    cor_path.parent.mkdir(parents=True, exist_ok=True)
    cor_path.write_text("{not valid json", encoding="utf-8")

    # 4. Symlink verdict store campaign
    p_sym = cockpit.plan_campaign_action(
        tmp_path, "Symlink store campaign",
        [{"wp_id": "WP-1", "title": "Symlink store"}], use_worktrees=False)
    cid_sym = p_sym["campaign_id"]
    sym_path = cockpit.verdict_store_path(tmp_path, cid_sym)
    sym_path.parent.mkdir(parents=True, exist_ok=True)
    victim = tmp_path / "victim.json"
    victim.write_text("{}", encoding="utf-8")
    os.symlink(str(victim), str(sym_path))

    fixture = {
        "ids": {
            "verified": cid_ver,
            "legacy": cid_leg,
            "corrupt": cid_cor,
            "symlink": cid_sym,
        },
        "list": cockpit.list_payload(tmp_path),
        "details": {
            "verified": cockpit.detail_payload(tmp_path, cid_ver),
            "legacy": cockpit.detail_payload(tmp_path, cid_leg),
            "corrupt": cockpit.detail_payload(tmp_path, cid_cor),
            "symlink": cockpit.detail_payload(tmp_path, cid_sym),
        },
    }
    fixture_path = tmp_path / "cockpit_payloads.json"
    fixture_path.write_text(json.dumps(fixture), encoding="utf-8")

    result = subprocess.run(
        [shutil.which("node"), "-e", NODE_REAL_PAYLOAD_TEST,
         str(VIEW), str(fixture_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "real cockpit payload rendering OK" in result.stdout
