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
source = source.replace('export function CampaignCockpit', 'function CampaignCockpit');
source += '\nglobalThis.api = { verdictPanel, verdictTone, verdictLabel, isLegacyVerdict };';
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
        timeout=20,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "campaign verdict rendering OK" in result.stdout
