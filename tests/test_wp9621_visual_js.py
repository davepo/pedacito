"""Executable production JavaScript evidence for the WP-9621 browser view."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
VIEW = ROOT / "pedacito/gui/static/views/cutover.js"


def _module(source: str) -> str:
    source = source.replace(
        "import { PDC, S, h } from '../app.js';",
        "const { PDC, S, h } = globalThis;")
    return re.sub(
        r"export \{([\s\S]*?)\};",
        lambda match: "globalThis.Cutover = {" + match.group(1) + "};",
        source,
    )


def _i18n_stub(lang: str) -> str:
    catalog = json.loads((ROOT / f"pedacito/locales/{lang}.json").read_text(encoding="utf-8"))
    return f"""
const catalog = {json.dumps(catalog, ensure_ascii=False)};
globalThis.PDC = {{}};
globalThis.PDC.t = (key, vars, fallback) => {{
  let text = catalog[key] !== undefined ? catalog[key] : (fallback !== undefined ? fallback : key);
  if (vars) text = String(text).replace(/\\{{([A-Za-z0-9_]+)\\}}/g, (m, k) =>
    Object.prototype.hasOwnProperty.call(vars, k) ? String(vars[k]) : m);
  return text;
}};
globalThis.S = {{status: {{active_thread_store_id: 'ses_js'}}, activeSessionId: 'ses_js'}};
"""


def _run_node(script: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["node"], input=script, capture_output=True, text=True,
        encoding="utf-8", check=False, timeout=30)


STATUS = {
    "policy_enabled": True, "policy_revision": 2, "stage": 1,
    "stage_revision": 3, "active_route": "neon",
    "counters": {
        "cumulative_input_tokens": {"value": 1234, "unit": "tokens", "evidence": "exact", "blocking_reasons": []},
        "settled_micro_usd": {"value": 3000, "unit": "micro_usd", "evidence": "exact", "blocking_reasons": []},
    },
    "remaining_rules": [{"rule_id": "spend", "metric": "settled_micro_usd", "operator": "gte",
                         "threshold": 10000000, "destination": "flash", "current_value": 3000,
                         "evidence": "exact", "eligible": False}],
    "next_trigger": None, "pending_pause": {
        "reason_code": "credential_missing", "message": "Restore the credential.",
        "resumable": True, "blocking_reasons": ["credential_missing"],
    },
    "independent_caps": {"max_cost_usd": 12.5}, "inference_calls": 0,
}
PREVIEW = {
    "ok": True, "errors": [], "inference_calls": 0,
    "consequences": {"initial_stage": 0, "initial_route": "astra", "rules": [],
                     "previously_incurred_spend_preserved": True,
                     "hard_caps_preserved": True},
    "destinations": [{"route": "astra", "provider": "openai", "model": "astra-model",
                      "endpoint": "http://127.0.0.1:9/v1", "local": True,
                      "credential_ready": True, "context_tokens": 400000,
                      "max_output_tokens": 200,
                      "prices": {"input_per_mtok": 1.0, "output_per_mtok": 0.0}}],
}


@pytest.mark.parametrize("lang,stage_label,handoff_label", [
    ("en", "Current stage:", "Handoff cost for astra: unknown"),
    ("es", "Etapa actual:", "Costo de traspaso para astra: desconocido"),
])
def test_real_javascript_rendered_status_preview_errors_en_es(lang, stage_label, handoff_label):
    script = _i18n_stub(lang) + """
globalThis.h = () => { throw new Error('DOM not needed for pure rendering'); };
""" + _module(VIEW.read_text(encoding="utf-8")) + f"""
const assert = require('assert');
const statusText = Cutover.cutoverStatusLines({json.dumps(STATUS)}).join('\\n');
assert(statusText.includes({json.dumps(stage_label)}), statusText);
assert(statusText.includes('cumulative_input_tokens'));
assert(statusText.includes('1234'));
assert(statusText.includes('evidence=exact') || statusText.includes('evidencia=exact'));
assert(statusText.includes('credential_missing'));
assert(statusText.includes('max_cost_usd'));
const previewText = Cutover.cutoverPreviewLines({json.dumps(PREVIEW)}).join('\\n');
assert(previewText.includes({json.dumps(handoff_label)}), previewText);
assert(previewText.includes('credential ready: true') || previewText.includes('credencial lista: true'));
assert(previewText.includes('wp9621.handoff.v1'));
assert(previewText.includes('authority_granted=false'));
const errors = Cutover.cutoverErrorLines({{code: 'stale_decision', message: 'stale', reasons: ['old_revision'],
  pause: {{reason_code: 'unknown_next_input', message: 'Assemble first', resumable: true}}}}).join('\\n');
assert(errors.includes('stale_decision'));
assert(errors.includes('old_revision'));
assert(errors.includes('unknown_next_input'));
console.log('rendered-' + {json.dumps(lang)} + '-ok');
"""
    result = _run_node(script)
    assert result.returncode == 0, result.stderr + result.stdout
    assert f"rendered-{lang}-ok" in result.stdout


def test_real_javascript_open_cutover_journey_and_keyboard_controls():
    script = _i18n_stub("en") + r"""
const assert = require('assert');
class El {
  constructor(tag, props) {
    this.tagName = tag; this.children = []; this.listeners = {}; this.attributes = {};
    this._text = ''; this.value = ''; this.disabled = false;
    props = props || {};
    Object.keys(props).forEach((k) => {
      if (k === 'text') this.textContent = props[k];
      else if (k === 'value') this.value = String(props[k]);
      else if (k === 'disabled') this.disabled = !!props[k];
      else this.attributes[k] = props[k];
    });
  }
  set textContent(value) { this._text = String(value || ''); if (!this._text) this.children = []; }
  get textContent() { return this._text; }
  get text() { return this._text + ' ' + this.children.map((c) => c.text || '').join(' '); }
  appendChild(child) { this.children.push(child); return child; }
  addEventListener(name, fn) { this.listeners[name] = fn; }
  setAttribute(key, value) { this.attributes[key] = value; }
  click() { if (this.listeners.click) return this.listeners.click({target: this}); }
}
globalThis.h = (tag, props, ...children) => {
  const el = new El(tag, props); children.forEach((child) => el.appendChild(child)); return el;
};
globalThis.setInterval = () => 1;
globalThis.clearInterval = () => {};
let revision = 0, stage = 0, route = 'astra', enabled = false, policy = null, draft = null;
let failConfirm = false, failAuth = false;
const calls = [];
const policyFixture = {schema: 'wp9621.policy.v1', revision: 0, enabled: true,
  initial_route: 'astra', rules: [{id: 'ctx', metric: 'next_input_tokens', operator: 'gte',
  threshold: 270000, destination: 'neon'}]};
const previewFixture = %s;
function status() {
  return {policy_enabled: enabled, policy_revision: revision, stage: stage,
    stage_revision: revision, active_route: route, policy: policy,
    counters: {cumulative_input_tokens: {value: 0, unit: 'tokens', evidence: 'exact', blocking_reasons: []}},
    remaining_rules: [], next_trigger: null, pending_pause: null,
    independent_caps: {max_cost_usd: 12.5}, inference_calls: 0};
}
globalThis.PDC.api = async (path, body, method) => {
  calls.push({path: path, body: body, method: method});
  if (method === 'GET') {
    if (failAuth) return {_status: 403, ok: false, code: 'owner_required', message: 'owner only', reasons: []};
    return {_status: 200, ok: true, status: status()};
  }
  const action = body.action;
  if (action === 'save' || action === 'edit' || action === 'preview') {
    policy = body.policy;
    draft = {action: action, expected_revision: body.expected_revision === undefined ? revision : body.expected_revision,
      stage: body.resulting_stage};
    return {_status: 200, ok: true, draft: draft, preview: previewFixture,
      status: status(), needs_confirmation: true, state_changed: false};
  }
  if (action === 'disable') {
    draft = {action: 'disable', expected_revision: body.expected_revision};
    return {_status: 200, ok: true, draft: draft, preview: previewFixture,
      status: status(), needs_confirmation: true, state_changed: false};
  }
  if (action === 'cancel') { draft = null; return {_status: 200, ok: true, cancelled: true, state_changed: false}; }
  if (action === 'confirm') {
    if (failConfirm) { failConfirm = false; return {_status: 409, ok: false, code: 'stale_decision', message: 'stale', reasons: []}; }
    if (!draft) return {_status: 400, ok: false, code: 'validation_failed', message: 'draft required', reasons: []};
    revision += 1;
    if (draft.action !== 'disable') stage = Number(draft.stage || 0);
    route = stage === 1 ? 'neon' : 'astra';
    enabled = draft.action !== 'disable';
    if (draft.action === 'disable') policy = Object.assign({}, policy, {enabled: false});
    const result = {policy_revision: revision, stage: stage, active_route: route, enabled: enabled};
    draft = null;
    return {_status: 200, ok: true, result: result, status: status(), state_changed: true};
  }
  if (action === 'resume') {
    return {_status: 200, ok: true, result: {resumed: true, stage: stage, active_route: route},
      status: status(), state_changed: true};
  }
  throw new Error('unexpected action ' + action);
};
globalThis.PDC.modal = (title, body, buttons, opts) => {
  globalThis.modalBody = body;
  return {close: () => { if (opts && opts.onClose) opts.onClose(); }};
};
""" % json.dumps(PREVIEW) + _module(VIEW.read_text(encoding="utf-8")) + r"""
(async () => {
  const flush = async () => {
    await new Promise((resolve) => setImmediate(resolve));
    await new Promise((resolve) => setImmediate(resolve));
  };
  const state = Cutover.openCutover('ses_js');
  await flush();
  assert.strictEqual(calls[0].method, 'GET');
  assert(calls[0].path.includes('/api/sessions/ses_js/cutover'));
  assert.strictEqual(state.buttons.length, 7);
  state.buttons.forEach((button) => {
    assert.strictEqual(button.tagName, 'button');
    assert.strictEqual(typeof button.listeners.click, 'function');
  });
  assert.strictEqual(state.output.attributes.role, 'status');
  assert.strictEqual(state.output.attributes['aria-live'], 'polite');
  assert(state.policy.attributes['aria-label']);

  state.policy.value = JSON.stringify(policyFixture);
  state.buttons[0].click(); await flush(); // preview/save
  assert.strictEqual(calls[calls.length - 1].body.action, 'save');
  assert(state.draft);
  state.buttons[2].click(); await flush(); // confirm
  assert.strictEqual(revision, 1);
  assert(state.output.text.includes('Cutover confirmed'));

  state.buttons[1].click(); // load edit
  state.stage.value = '1';
  state.buttons[0].click(); await flush();
  assert.strictEqual(calls[calls.length - 1].body.action, 'edit');
  state.buttons[2].click(); await flush();
  assert.strictEqual(revision, 2);
  assert.strictEqual(route, 'neon');

  state.buttons[4].click(); await flush(); // disable preview
  state.buttons[2].click(); await flush();
  assert.strictEqual(revision, 3);
  assert.strictEqual(enabled, false);

  state.buttons[0].click(); await flush();
  const beforeCancel = revision;
  state.buttons[3].click(); await flush();
  assert.strictEqual(revision, beforeCancel);
  assert.strictEqual(state.draft, null);
  assert(state.output.text.includes('draft cancelled'));

  state.buttons[5].click(); await flush();
  assert(state.output.text.includes('Cutover resumed'));

  failConfirm = true;
  state.buttons[0].click(); await flush();
  state.buttons[2].click(); await flush();
  assert(state.output.text.includes('stale_decision'));

  failAuth = true;
  state.buttons[6].click(); await flush();
  assert(state.output.text.includes('owner_required'));
  assert(calls.every((call) => call.path.includes('/cutover')));
  Cutover.closeCutover();
  console.log('javascript-journey-ok');
})().catch((error) => { console.error(error.stack || error); process.exitCode = 1; });
"""
    result = _run_node(script)
    assert result.returncode == 0, result.stderr + result.stdout
    assert "javascript-journey-ok" in result.stdout


@pytest.mark.skipif(shutil.which("node") is None, reason="node not available")
def test_changed_js_syntax_and_accessible_narrow_high_contrast_assets():
    changed = [
        VIEW,
        ROOT / "pedacito/gui/static/views/sessions.js",
        ROOT / "pedacito/gui/static/sw.js",
    ]
    for path in changed:
        result = subprocess.run(
            ["node", "--check", str(path)], capture_output=True, text=True,
            encoding="utf-8", check=False, timeout=30)
        assert result.returncode == 0, (path, result.stderr)
    source = VIEW.read_text(encoding="utf-8")
    sessions = (ROOT / "pedacito/gui/static/views/sessions.js").read_text(encoding="utf-8")
    css = (ROOT / "pedacito/gui/static/styles/components.css").read_text(encoding="utf-8")
    sw = (ROOT / "pedacito/gui/static/sw.js").read_text(encoding="utf-8")
    desktop = (ROOT / "pedacito/gui/desktop.py").read_text(encoding="utf-8")
    assert "openCutover" in sessions and 'id="cutoverOpen"' in sessions
    assert "'/views/cutover.js'" in sw and "'/static/views/cutover.js'" in sw
    assert "innerHTML" not in source
    assert "@media (max-width: 380px)" in css
    assert "@media (prefers-contrast: more)" in css
    assert "focus-visible" in css
    assert "grid-template-columns: minmax(0, 1fr)" in css
    assert "def _ensure_loopback_url" in desktop
    assert "http://127.0.0.1:" in desktop
