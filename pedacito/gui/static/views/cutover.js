// WP-9621 owner-only session cutover journey. Native controls, zero inference.
// Status polling reads only the server's short-TTL cached projection.
import { PDC, S, h } from '../app.js';

const POLL_MS = 5000;
let active = null;

function t(key, fallback, vars) {
  return PDC.t(key, vars || null, fallback);
}

function cutoverMoney(micro) {
  if (micro === null || micro === undefined || micro === '') return t('gui.cutover.unknown', 'unknown');
  const value = Number(micro);
  if (!Number.isFinite(value)) return t('gui.cutover.unknown', 'unknown');
  return '$' + (value / 1000000).toFixed(6);
}

function cutoverStatusLines(status) {
  const lines = [];
  if (!status) return [t('gui.cutover.unavailable', 'Cutover status is unavailable.')];
  if (status.no_chain_enabled) {
    lines.push(t('cli.cutover.status.no_chain',
      'No session cutover chain is enabled; the legacy dispatch path is in charge (zero inference).'));
    lines.push(t('cli.cutover.status.inference',
      'Inference calls: {n} (viewing/refresh is zero inference)', { n: status.inference_calls || 0 }));
    return lines;
  }
  lines.push(t('cli.cutover.status.header',
    'Session cutover chain: {state} (policy revision {rev}, stage {stage}/{stage_rev})', {
      state: status.policy_enabled ? t('gui.cutover.enabled', 'enabled') : t('gui.cutover.disabled', 'disabled'),
      rev: status.policy_revision, stage: status.stage, stage_rev: status.stage_revision,
    }));
  lines.push(t('gui.cutover.current_stage',
    'Current stage: {stage} (stage revision {stage_rev}); active route: {route}', {
      stage: status.stage, stage_rev: status.stage_revision, route: status.active_route || '-',
    }));
  const counters = status.counters || {};
  Object.keys(counters).sort().forEach((name) => {
    const item = counters[name] || {};
    const value = item.unit === 'micro_usd' ? cutoverMoney(item.value)
      : (item.value === null || item.value === undefined ? t('gui.cutover.unknown', 'unknown') : String(item.value));
    const reasons = (item.blocking_reasons || []).join(', ');
    lines.push(t('gui.cutover.counter',
      '{name}: {value} [evidence={evidence}; confidence={evidence}]{reasons}', {
        name: name, value: value, evidence: item.evidence || 'unknown',
        reasons: reasons ? '; reasons=' + reasons : '',
      }));
  });
  const remaining = status.remaining_rules || [];
  const trigger = status.next_trigger || remaining[0];
  if (trigger) {
    lines.push(t('cli.cutover.status.next_trigger',
      'Next trigger: rule {rule} on {metric} {op} {threshold} -> {dest} (current {current}, evidence {evidence})', {
        rule: trigger.rule_id, metric: trigger.metric, op: trigger.operator,
        threshold: trigger.threshold, dest: trigger.destination,
        current: trigger.current_value, evidence: trigger.evidence,
      }));
    lines.push(t('gui.cutover.trigger_eligible', 'Trigger eligible now: {eligible}', {
      eligible: String(!!trigger.eligible),
    }));
  } else {
    lines.push(t('cli.cutover.status.no_trigger', 'Next trigger: none eligible yet.'));
  }
  const pause = status.pending_pause;
  if (pause) {
    lines.push(t('cli.cutover.status.pause',
      'Paused: {reason} — {message} (resumable: {resumable})', {
        reason: pause.reason_code, message: pause.message, resumable: String(!!pause.resumable),
      }));
    if ((pause.blocking_reasons || []).length) {
      lines.push(t('gui.cutover.reason', 'Reason: {reason}', {
        reason: pause.blocking_reasons.join(', '),
      }));
    }
  } else if (status.last_decision) {
    const decision = status.last_decision;
    lines.push(t('cli.cutover.status.last_decision',
      'Last decision: {code} ({src} -> {dst}, max liability {liab})', {
        code: decision.reason_code, src: decision.source_route, dst: decision.destination_route,
        liab: cutoverMoney(decision.maximum_liability_micro_usd),
      }));
  }
  lines.push(t('cli.cutover.status.caps',
    'Independent caps (always enforced, even after cutover):'));
  const caps = status.independent_caps || {};
  const capNames = Object.keys(caps).sort();
  if (!capNames.length) lines.push(t('gui.cutover.unknown', 'unknown'));
  capNames.forEach((name) => {
    const raw = caps[name];
    const value = name.endsWith('_usd') ? cutoverMoney(Math.round(Number(raw || 0) * 1000000)) : String(raw);
    lines.push(name + ': ' + value);
  });
  lines.push(t('cli.cutover.status.inference',
    'Inference calls: {n} (viewing/refresh is zero inference)', { n: status.inference_calls || 0 }));
  return lines;
}

function cutoverPreviewLines(preview) {
  const lines = [];
  if (!preview) return lines;
  lines.push(preview.ok
    ? t('cli.cutover.preview.ok', 'Policy preview: valid. Consequences:')
    : t('cli.cutover.preview.invalid', 'Policy preview: INVALID — no state was changed.'));
  (preview.errors || []).forEach((error) => {
    lines.push('[' + (error.code || 'error') + ']: ' + (error.message || ''));
    (error.reasons || []).forEach((reason) => lines.push('reason: ' + reason));
  });
  lines.push(t('gui.cutover.permitted_data',
    'Permitted data: only the approved wp9621.handoff.v1 allowlisted projection; credentials, private reasoning and provider response/cache/continuation IDs are excluded; authority_granted=false.'));
  const consequences = preview.consequences || {};
  if (consequences.initial_route) {
    lines.push(t('cli.cutover.preview.stages',
      'Initial stage {stage} on route {route}; rules advance stages monotonically:', {
        stage: consequences.initial_stage, route: consequences.initial_route,
      }));
  }
  (consequences.rules || []).forEach((rule) => {
    lines.push('stage ' + rule.stage + ': ' + rule.metric + ' ' + rule.operator + ' '
      + rule.threshold + (rule.mode ? ' (' + rule.mode + ')' : '') + ' -> ' + rule.destination);
  });
  (preview.destinations || []).forEach((dest) => {
    const prices = dest.prices || {};
    lines.push(t('cli.cutover.preview.destination',
      'Destination {route}: {provider}/{model} @ {endpoint} (local: {local}, credential ready: {ready}, in ${pin}/Mtok, out ${pout}/Mtok, context {ctx}, max output {maxout})', {
        route: dest.route, provider: dest.provider, model: dest.model, endpoint: dest.endpoint,
        local: String(!!dest.local), ready: String(!!dest.credential_ready),
        pin: prices.input_per_mtok, pout: prices.output_per_mtok,
        ctx: dest.context_tokens, maxout: dest.max_output_tokens,
      }));
    lines.push(t('gui.cutover.handoff_cost',
      'Handoff cost for {route}: unknown until the approved projection is assembled at dispatch; input price ${price}/Mtok, context {context} tokens; preview sends no payload and calls no model.', {
        route: dest.route, price: prices.input_per_mtok, context: dest.context_tokens,
      }));
  });
  if (consequences.previously_incurred_spend_preserved) {
    lines.push(t('cli.cutover.preview.spend_preserved',
      'Previously incurred spend and liability are preserved.'));
  }
  if (consequences.hard_caps_preserved) {
    lines.push(t('cli.cutover.preview.caps_preserved',
      'Independent hard caps remain enforced on every destination.'));
  }
  lines.push(t('cli.cutover.preview.inference',
    'Inference calls: {n} (preview is zero inference)', { n: preview.inference_calls || 0 }));
  return lines;
}

function cutoverErrorLines(payload) {
  const lines = [t('gui.cutover.error', 'Cutover refused [{code}]: {message}', {
    code: payload.code || 'error', message: payload.message || payload.detail || 'unknown',
  })];
  (payload.reasons || []).forEach((reason) => lines.push(t('gui.cutover.reason', 'Reason: {reason}', { reason: reason })));
  if (payload.pause) {
    lines.push(t('cli.cutover.status.pause',
      'Paused: {reason} — {message} (resumable: {resumable})', {
        reason: payload.pause.reason_code, message: payload.pause.message,
        resumable: String(!!payload.pause.resumable),
      }));
  }
  return lines;
}

function field(labelText, control) {
  return h('label', { class: 'cutover-field' },
    h('span', { text: labelText }), control);
}

function openCutover(sessionId) {
  const statusNow = S.status || {};
  const sid = String(sessionId || statusNow.active_thread_store_id
    || S.activeSessionId || 'gui-default');
  closeCutover();
  const output = h('div', { class: 'cutover-output', role: 'status', 'aria-live': 'polite', 'aria-atomic': 'false' });
  const policy = h('textarea', {
    class: 'cutover-policy', rows: 10, spellcheck: false,
    'aria-label': t('gui.cutover.policy', 'Cutover policy JSON'),
    placeholder: '{"schema":"wp9621.policy.v1","enabled":true,"initial_route":"...","rules":[]}',
  });
  const expected = h('input', { type: 'number', min: 0, step: 1, value: '0',
    'aria-label': t('gui.cutover.expected_revision', 'Expected policy revision') });
  const stage = h('input', { type: 'number', min: 0, step: 1, value: '0',
    'aria-label': t('gui.cutover.stage', 'Resulting stage') });
  const expectedStage = h('input', { type: 'number', min: 0, step: 1, value: '0',
    'aria-label': t('gui.cutover.expected_stage_revision', 'Expected stage revision') });
  const resumeStage = h('input', { type: 'number', min: 0, step: 1, value: '0',
    'aria-label': t('gui.cutover.resume_stage', 'Resume stage') });
  const previewButton = h('button', { type: 'button', class: 'primary',
    text: t('gui.cutover.preview', 'Preview') });
  const editButton = h('button', { type: 'button', text: t('gui.cutover.edit', 'Edit') });
  const confirmButton = h('button', { type: 'button', class: 'primary',
    text: t('gui.cutover.confirm', 'Confirm'), disabled: true });
  const cancelButton = h('button', { type: 'button',
    text: t('gui.cutover.cancel', 'Cancel draft') });
  const disableButton = h('button', { type: 'button', class: 'danger',
    text: t('gui.cutover.disable', 'Disable') });
  const resumeButton = h('button', { type: 'button',
    text: t('gui.cutover.resume', 'Resume') });
  const refreshButton = h('button', { type: 'button',
    text: t('gui.cutover.refresh', 'Refresh') });
  const buttons = [previewButton, editButton, confirmButton, cancelButton,
    disableButton, resumeButton, refreshButton];
  const body = h('div', { class: 'cutover-view' },
    h('p', { class: 'cutover-zero', text: t('gui.cutover.zero_inference',
      'Viewing, polling and refresh are zero inference. Mutations require the active owner and revision checks.') }),
    field(t('gui.cutover.policy', 'Cutover policy JSON'), policy),
    h('div', { class: 'cutover-grid' },
      field(t('gui.cutover.expected_revision', 'Expected policy revision'), expected),
      field(t('gui.cutover.stage', 'Resulting stage'), stage),
      field(t('gui.cutover.expected_stage_revision', 'Expected stage revision'), expectedStage),
      field(t('gui.cutover.resume_stage', 'Resume stage'), resumeStage)),
    h('div', { class: 'cutover-actions', role: 'group',
      'aria-label': t('gui.cutover.actions', 'Cutover actions') }, buttons),
    output);
  const state = { sid: sid, mode: 'save', draft: null, status: null,
    timer: 0, closed: false, busy: false, modal: null, output: output,
    policy: policy, expected: expected, stage: stage,
    expectedStage: expectedStage, resumeStage: resumeStage,
    confirmButton: confirmButton, buttons: buttons };
  active = state;

  function lines(items, isError) {
    output.textContent = '';
    (items || []).forEach((line) => {
      output.appendChild(h('div', {
        class: 'cutover-line' + (isError ? ' error' : ''), text: String(line),
      }));
    });
  }
  function setBusy(value) {
    state.busy = !!value;
    output.setAttribute('aria-busy', state.busy ? 'true' : 'false');
    buttons.forEach((button) => { button.disabled = state.busy; });
    if (!state.busy) confirmButton.disabled = !state.draft;
  }
  function showStatus(status) {
    state.status = status || null;
    if (status) {
      expected.value = String(status.policy_revision || 0);
      expectedStage.value = String(status.stage_revision || 0);
      stage.value = String(status.stage || 0);
      resumeStage.value = String(status.stage || 0);
    }
    lines(cutoverStatusLines(status), false);
  }
  function showPreview(payload) {
    state.draft = payload.draft || null;
    confirmButton.disabled = !state.draft;
    if (payload.draft) expected.value = String(payload.draft.expected_revision);
    lines(cutoverPreviewLines(payload.preview), payload.ok === false);
    if (payload.status) state.status = payload.status;
  }
  function fail(payload) {
    lines(cutoverErrorLines(payload || {}), true);
  }
  async function request(action, data, refresh, periodic) {
    const backgroundPoll = action === 'status' && periodic === true;
    if (state.closed || state.busy) return null;
    if (!backgroundPoll) setBusy(true);
    const path = '/api/sessions/' + encodeURIComponent(sid) + '/cutover'
      + (action === 'status' && refresh ? '?refresh=1' : '');
    const preserveDraft = () => backgroundPoll && (state.draft || state.mode === 'edit');
    try {
      const payload = await PDC.api(path, action === 'status' ? undefined : data, action === 'status' ? 'GET' : 'POST');
      if (!payload) return null;
      if (payload._status >= 400 || payload.code) {
        if (!preserveDraft()) fail(payload);
        return payload;
      }
      if (action === 'status') {
        if (preserveDraft()) state.status = payload.status || null;
        else showStatus(payload.status);
      } else if (action === 'preview' || action === 'save' || action === 'edit' || action === 'disable') showPreview(payload);
      else if (action === 'cancel') {
        state.draft = null;
        state.mode = 'save';
        previewButton.textContent = t('gui.cutover.preview', 'Preview');
        confirmButton.disabled = true;
        lines([t('cli.cutover.cancel.ok',
          'Cutover draft cancelled; no state changed and no inference was called.')], false);
      } else if (action === 'confirm') {
        if (payload.ok === false && payload.preview) {
          showPreview(payload);
          return payload;
        }
        state.draft = null;
        state.mode = 'save';
        previewButton.textContent = t('gui.cutover.preview', 'Preview');
        confirmButton.disabled = true;
        const result = payload.result || {};
        lines([t('gui.cutover.confirmed',
          'Cutover confirmed at revision {rev}, stage {stage} on route {route}.', {
            rev: result.policy_revision, stage: result.stage, route: result.active_route,
          })].concat(cutoverStatusLines(payload.status)), payload.ok === false);
        if (payload.status) state.status = payload.status;
      } else if (action === 'resume') {
        const result = payload.result || {};
        lines((payload.ok ? [t('cli.cutover.resume.ok',
          'Cutover resumed: stage {stage} on route {route}.', {
            stage: result.stage, route: result.active_route,
          })] : [t('cli.cutover.resume.paused',
            'Resume did not complete; still paused: {message}', {
              message: (result.pending_pause || {}).message || 'blocked',
            })]).concat(cutoverStatusLines(payload.status)), !payload.ok);
        if (payload.status) state.status = payload.status;
      }
      return payload;
    } catch (error) {
      if (!preserveDraft()) {
        fail({ code: 'connection_failed', message: String(error && error.message || error) });
      }
      return null;
    } finally {
      if (!backgroundPoll && !state.closed) setBusy(false);
    }
  }
  function revisionBody(action) {
    return { action: action,
      expected_revision: Number(expected.value),
      resulting_stage: Number(stage.value),
      expected_stage_revision: Number(expectedStage.value),
      resume_stage: Number(resumeStage.value) };
  }
  function readPolicy() {
    try {
      const value = JSON.parse(policy.value);
      if (!value || typeof value !== 'object' || Array.isArray(value)) throw new Error('policy must be an object');
      return value;
    } catch (error) {
      fail({ code: 'invalid_policy', message: String(error && error.message || error) });
      return null;
    }
  }

  previewButton.addEventListener('click', () => {
    const value = readPolicy();
    if (!value) return;
    const data = revisionBody(state.mode);
    data.policy = value;
    request(state.mode, data, false);
  });
  editButton.addEventListener('click', () => {
    state.mode = 'edit';
    if (state.status && state.status.policy) {
      policy.value = JSON.stringify(state.status.policy, null, 2);
      expected.value = String(state.status.policy_revision || 0);
      stage.value = String(state.status.stage || 0);
    }
    previewButton.textContent = t('gui.cutover.preview_edit', 'Preview edit');
    lines([t('gui.cutover.edit_loaded',
      'Edit loaded. Review the policy and resulting stage, then Preview edit; nothing changed yet.')], false);
  });
  confirmButton.addEventListener('click', () => request('confirm', { action: 'confirm' }, false));
  cancelButton.addEventListener('click', () => request('cancel', { action: 'cancel' }, false));
  disableButton.addEventListener('click', () => request('disable', revisionBody('disable'), false));
  resumeButton.addEventListener('click', () => request('resume', revisionBody('resume'), false));
  refreshButton.addEventListener('click', () => request('status', undefined, true));
  state.modal = PDC.modal(t('gui.cutover.title', 'Session cutover'), body, [
    { label: t('common.close', 'Close'), onclick: () => closeCutover() },
  ], { wide: true, onClose: () => {
    state.closed = true;
    if (state.timer) clearInterval(state.timer);
    if (active === state) active = null;
  } });
  request('status', undefined, false);
  state.timer = setInterval(() => request('status', undefined, false, true), POLL_MS);
  return state;
}

function closeCutover() {
  if (!active) return;
  const state = active;
  active = null;
  state.closed = true;
  if (state.timer) clearInterval(state.timer);
  if (state.modal && typeof state.modal.close === 'function') state.modal.close();
}

export { POLL_MS, closeCutover, cutoverErrorLines, cutoverMoney,
  cutoverPreviewLines, cutoverStatusLines, openCutover };
