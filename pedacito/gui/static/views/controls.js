// Both the desktop webview and browser attach to the owner's control plane.
import { html, useEffect, useRef, useState } from '../vendor.js';
import { PDC, RT, S } from '../app.js';

function request(state, kind, payload) {
  const id = Array.from(crypto.getRandomValues(new Uint32Array(4))).join('-');
  return { kind, payload, command_id: id, root_task_id: state.root_task_id,
    attempt_id: state.attempt_id, revision: state.revision, expected_version: state.version };
}

export function composerControl(kind, payload) {
  const view = RT.runControls;
  if (!view || view.epoch !== RT.sessionEpoch || view.sid !== S.activeSessionId) return null;
  return view.submit(kind, payload);
}

function describe(value) {
  if (Array.isArray(value)) return value.map(describe).join(' · ') || 'None';
  if (value && typeof value === 'object') return Object.entries(value)
    .filter(([, v]) => v !== '' && v != null)
    .map(([key, v]) => key.replace(/_/g, ' ') + ': ' + describe(v)).join(' · ') || '—';
  return String(value ?? '—');
}

function Details({ state }) {
  const comparison = state.comparison;
  return html`
    <div><b>Progress</b> · ${describe(state.progress)}</div>
    <div><b>Context</b> · ${describe(state.context)}</div>
    <div><b>Pending approvals</b> · ${describe(state.pending_approvals)}</div>
    <div><b>Blockers</b> · ${describe(state.blockers)}</div>
    <div><b>Criteria changes</b> · ${state.criteria_diff.changed_any ? '' : 'None'}</div>
    ${(state.criteria_diff.added || []).map(v => html`<div>+ ${describe(v)}</div>`)}
    ${(state.criteria_diff.removed || []).map(v => html`<div>− ${describe(v)}</div>`)}
    ${(state.criteria_diff.changed || []).map(v => html`<div>${v.old_text} → ${v.new_text}</div>`)}
    ${state.attempts.map(a => html`<div key=${a.attempt_id}>
      <b>Attempt ${a.attempt_id}</b> · ${a.model || 'inherited model'} · ${a.strategy || 'original strategy'}
      ${a.from_checkpoint ? ' · ' + a.from_checkpoint : ''}
    </div>`)}
    ${comparison.differences ? html`<b>Attempt ${comparison.attempt_a} → ${comparison.attempt_b}</b>` : null}
    ${Object.entries(comparison.differences || {}).map(([name, pair]) =>
      html`<div key=${name}>${name.replace(/_/g, ' ')}: ${describe(pair.a)} → ${describe(pair.b)}</div>`)}
    ${Object.values(state.hunks).flat().map(h => html`<div key=${h.command_id}>
      <b>${h.file} · hunk ${h.hunk_id} v${h.revision}</b>
      <pre style="white-space:pre-wrap">− ${h.original}${'\n'}+ ${h.revised}</pre>
    </div>`)}
  `;
}

export function RunControls({ agent, turn }) {
  const [state, update] = useState(null);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [open, setOpen] = useState(false);
  const [ack, setAck] = useState('');
  const refresh = useRef(null);
  const pending = useRef(null);
  const path = agent ? '/api/agents/' + encodeURIComponent(agent) + '/control' : '/api/control';
  const sid = S.activeSessionId, epoch = RT.sessionEpoch;
  const current = () => epoch === RT.sessionEpoch && sid === S.activeSessionId;
  useEffect(() => {
    let closed = false, seq = 0, timer;
    async function load() {
      clearTimeout(timer);
      const stamp = ++seq;
      try {
        const reply = await (agent ? PDC.api(path) : PDC.api(path + '/snapshot', {}));
        if (closed || stamp !== seq || !current()) return;
        if (reply.control) {
          update(reply.control);
          setError('');
        } else if (reply._status !== 404) setError(reply.detail || 'Controls unavailable');
      } catch (_) {
        if (!closed && current()) setError('Reconnecting…');
      } finally {
        if (!closed && stamp === seq && current() && (turn || open || agent))
          timer = setTimeout(load, 1500);
      }
    }
    refresh.current = load;
    load();
    return () => { closed = true; clearTimeout(timer); };
  }, [path, turn, open, epoch, sid, S.status.profile, S.connLost]);

  async function submit(kind, payload = {}) {
    if (!current() || !state || busy) return { ok: false, detail: 'Refresh session controls' };
    // Keep the exact command across a lost acknowledgment. A changed action
    // always gets a fresh id, even if the previous one is still pending.
    const key = JSON.stringify([path, kind, payload]);
    if (!pending.current || pending.current.key !== key)
      pending.current = { key, body: request(state, kind, payload) };
    setBusy(true);
    try {
      const reply = await PDC.api(path, pending.current.body);
      if (reply.status) pending.current = null;
      if (current()) setAck([reply.status, reply.detail || reply.error].filter(Boolean).join(' · '));
      return reply;
    } catch (_) {
      setError('No acknowledgment. Repeat the same command to check delivery.');
      return { ok: false };
    } finally {
      setBusy(false);
      if (current()) refresh.current();
    }
  }
  useEffect(() => {
    if (agent || !state) return;
    const view = { epoch, sid, submit };
    RT.runControls = view;
    return () => { if (RT.runControls === view) RT.runControls = null; };
  }, [state, busy, epoch, sid, agent]);
  if (!state) return error ? html`<span role="status">${error}</span>` : null;
  const label = state.fenced ? 'Cancelled' : state.paused ? 'Paused'
    : state.in_flight ? 'Running' : 'Idle';
  const prompt = (kind, question, make) => async () => {
    const value = await PDC.prompt(question, '', 'Submit');
    if (value && value.trim()) await submit(kind, make(value.trim()));
  };
  const revise = async () => {
    const id = await PDC.prompt('Hunk ID', '', 'Next');
    if (!id) return;
    const history = state.hunks[id] || [];
    const last = history[history.length - 1] || {};
    const revised = await PDC.prompt('Replacement for ' + id, last.revised || '', 'Revise');
    if (revised != null) await submit('revise_hunk', { hunk_id: id, revised,
      original: last.revised || '', file: last.file || '', base_revision: history.length });
  };
  const last = state.commands.slice().sort((a, b) => b.seq - a.seq)[0];
  const disabled = busy || state.fenced;
  return html`
    <div class="small-text" style="max-height:12rem;overflow:auto;overflow-wrap:anywhere">
      <div class="row" style="flex-wrap:wrap">
        <button class="small ghost" aria-expanded=${open} onClick=${() => setOpen(!open)}>
          ${open ? '▾' : '▸'} ${label} · ${state.boundary} · ${state.pending.length} pending · ${state.queued} queued
        </button>
        ${agent ? html`
          <button class="small" disabled=${disabled} onClick=${prompt('steer', 'Steer now', text => ({ text }))}>Steer now</button>
          <button class="small" disabled=${disabled} onClick=${prompt('queue_next', 'Queue next', text => ({ text }))}>Queue next</button>` : null}
        ${turn || agent || state.paused ? html`
          <button class="small" disabled=${disabled || state.paused} onClick=${() => submit('pause')}>Pause</button>
          <button class="small" disabled=${disabled || !state.paused} onClick=${() => submit('resume')}>Resume</button>
          <button class="small danger" disabled=${disabled} onClick=${() => submit('cancel')}>Cancel</button>` : null}
        <span role="status">${error || (last && (!ack || ack.startsWith('pending_boundary'))
          ? last.kind + ' · ' + last.status : ack)}</span>
      </div>
      ${open ? html`
        <div>Branch <b>${state.active_branch}</b> · checkpoint ${state.checkpoint_id || '—'} · attempt ${state.attempt_id} · criteria v${state.criteria_version}</div>
        <div class="row" style="flex-wrap:wrap">
          <button class="small" disabled=${disabled} onClick=${prompt('branch', 'Branch name and checkpoint', value => {
            const [branch, checkpoint_id] = value.split(/\s+/); return { branch, checkpoint_id };
          })}>Branch</button>
          <button class="small" disabled=${disabled} onClick=${prompt('compare', 'Two attempt numbers', v => ({ attempts: v.split(/\s+/) }))}>Compare attempts</button>
          <button class="small" disabled=${disabled} onClick=${revise}>Revise hunk</button>
          <button class="small" disabled=${disabled || state.in_flight || state.paused}
            onClick=${prompt('retry', 'Retry strategy on ' + state.context.model, strategy => ({
              strategy, model: state.context.model, from_checkpoint: state.checkpoint_id }))}>Retry</button>
        </div>
        <${Details} state=${state} />
        ${state.commands.slice(-5).reverse().map(c => html`<div key=${c.command_id}>${c.kind} · ${c.status} · ${c.detail}</div>`)}
      ` : null}
    </div>`;
}
