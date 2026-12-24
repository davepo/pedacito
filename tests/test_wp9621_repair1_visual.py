"""WP-9621 repair 1 regressions for visual-owned F10 and F11."""
from __future__ import annotations

import uuid
from pathlib import Path

import pytest

from pedacito import instance_paths
from pedacito.gui import core, server
from pedacito.gui.routes import sessions as routes
from tests.test_wp9621_visual_common import (
    POLICY, cfg_for, forbid_model, policy_json, project, stored_session,
    transcript, tui_session,
)
from tests.test_wp9621_visual_js import _i18n_stub, _module, _run_node


def _billing_files(root):
    directory = instance_paths.project_state_dir(root) / "billing"
    return list(directory.glob("*.json")) if directory.is_dir() else []


def _gui_state(root, cfg, sid):
    state = core.State("gui-" + uuid.uuid4().hex[:10], load_global_threads=False)
    state.root = root
    state.cfg = cfg
    state.threads[state.thread_id]["session_store_id"] = sid
    return state


def _gui_call(method, sid, body=None):
    return routes._sessions_route(
        method, f"/api/sessions/{sid}/cutover", {}, body)


@pytest.mark.parametrize("action", ["edit", "disable", "resume"])
def test_gui_missing_chain_mutation_is_structured_and_creates_no_ledger(
        tmp_path, monkeypatch, action):
    root = project(tmp_path, ledger=False)
    cfg = cfg_for(root)
    sid = stored_session(root, mode="gui")
    monkeypatch.setattr(server, "STATE", _gui_state(root, cfg, sid))
    forbid_model(monkeypatch)

    if action == "edit":
        code, payload = _gui_call("POST", sid, {
            "action": "edit", "policy": POLICY, "expected_revision": 0,
            "resulting_stage": 0,
        })
        assert code == 200 and payload["needs_confirmation"] is True
        code, payload = _gui_call("POST", sid, {"action": "confirm"})
    elif action == "disable":
        code, payload = _gui_call("POST", sid, {
            "action": "disable", "expected_revision": 0,
        })
        assert code == 200 and payload["needs_confirmation"] is True
        code, payload = _gui_call("POST", sid, {"action": "confirm"})
    else:
        code, payload = _gui_call("POST", sid, {"action": "resume"})

    assert code == 409, payload
    assert payload["ok"] is False
    assert payload["code"] == "stale_decision"
    assert "no cutover policy" in payload["message"]
    assert _billing_files(root) == []


@pytest.mark.parametrize("action", ["edit", "disable", "resume"])
def test_tui_missing_chain_mutation_is_structured_and_creates_no_ledger(
        tmp_path, monkeypatch, action):
    root = project(tmp_path, ledger=False)
    cfg = cfg_for(root)
    sid = stored_session(root)
    session = tui_session(root, cfg, sid)
    forbid_model(monkeypatch)
    try:
        if action == "edit":
            session.handle_line(
                f"/cutover edit {policy_json()} --expected-revision 0 --stage 0")
            session.handle_line("/cutover confirm")
        elif action == "disable":
            session.handle_line("/cutover disable --expected-revision 0")
            session.handle_line("/cutover confirm")
        else:
            session.handle_line("/cutover resume")

        shown = transcript(session)
        assert "stale_decision" in shown
        assert "no cutover policy is configured" in shown
        assert _billing_files(root) == []
    finally:
        session.close()


def test_production_js_poll_preserves_draft_preview_inputs_and_edit_output():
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
globalThis.setInterval = (fn) => { globalThis.pollTick = fn; return 1; };
globalThis.clearInterval = () => {};
let revision = 1, stage = 0, stageRevision = 1;
const calls = [];
const policyFixture = {schema: 'wp9621.policy.v1', enabled: true,
  initial_route: 'astra', rules: []};
function status() {
  return {policy_enabled: true, policy_revision: revision, stage: stage,
    stage_revision: stageRevision, active_route: 'astra', policy: policyFixture,
    counters: {}, remaining_rules: [], next_trigger: null, pending_pause: null,
    independent_caps: {}, inference_calls: 0};
}
globalThis.PDC.api = async (path, body, method) => {
  calls.push({path: path, body: body, method: method});
  if (method === 'GET') return {_status: 200, ok: true, status: status()};
  if (body.action === 'cancel') return {_status: 200, ok: true, cancelled: true};
  return {_status: 200, ok: true, needs_confirmation: true,
    draft: {action: body.action, expected_revision: body.expected_revision,
      stage: body.resulting_stage},
    preview: {ok: true, errors: [], consequences: {}, destinations: [], inference_calls: 0},
    status: status()};
};
globalThis.PDC.modal = () => ({close: () => {}});
""" + _module((Path(__file__).resolve().parents[1] / "pedacito/gui/static/views/cutover.js").read_text(encoding="utf-8")) + r"""
(async () => {
  const flush = async () => {
    await new Promise((resolve) => setImmediate(resolve));
    await new Promise((resolve) => setImmediate(resolve));
  };
  const snapshot = (state) => ({
    policy: state.policy.value, expected: state.expected.value,
    expectedStage: state.expectedStage.value, stage: state.stage.value,
    resumeStage: state.resumeStage.value, output: state.output.text,
  });
  const state = Cutover.openCutover('ses_js');
  await flush();
  assert.strictEqual(typeof globalThis.pollTick, 'function');

  state.policy.value = JSON.stringify(policyFixture);
  state.buttons[0].click();
  await flush();
  assert(state.draft, 'preview must leave a pending draft');
  state.policy.value = '{"draft":"keep me"}';
  state.expected.value = '77';
  state.expectedStage.value = '88';
  state.stage.value = '99';
  state.resumeStage.value = '111';
  const draftBefore = snapshot(state);
  revision = 9; stage = 4; stageRevision = 12;
  await globalThis.pollTick();
  await flush();
  assert.deepStrictEqual(snapshot(state), draftBefore,
    'periodic poll clobbered an active draft/preview or its inputs');
  assert.strictEqual(state.status.policy_revision, 9,
    'background status should still refresh without rendering over the draft');
  assert.strictEqual(state.busy, false, 'background poll must not busy-lock draft controls');

  state.buttons[3].click();
  await flush();
  state.buttons[6].click();
  await flush();
  assert.strictEqual(state.expected.value, '9', 'manual refresh must still update inputs');
  assert.strictEqual(state.expectedStage.value, '12');
  assert.strictEqual(state.stage.value, '4');
  assert.strictEqual(state.resumeStage.value, '4');

  state.buttons[1].click();
  state.policy.value = '{"edit":"keep me"}';
  state.expected.value = '101';
  state.expectedStage.value = '102';
  state.stage.value = '103';
  state.resumeStage.value = '104';
  const editBefore = snapshot(state);
  revision = 10; stage = 5; stageRevision = 13;
  await globalThis.pollTick();
  await flush();
  assert.deepStrictEqual(snapshot(state), editBefore,
    'periodic poll clobbered active edit mode');
  assert.strictEqual(state.status.policy_revision, 10);
  assert(calls.every((call) => call.path.includes('/cutover')));
  Cutover.closeCutover();
  console.log('wp9621-repair1-poll-ok');
})().catch((error) => { console.error(error.stack || error); process.exitCode = 1; });
"""
    result = _run_node(script)
    assert result.returncode == 0, result.stderr + result.stdout
    assert "wp9621-repair1-poll-ok" in result.stdout
