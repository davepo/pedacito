// Both the desktop webview and browser attach to the owner's control plane.
import { html, useEffect, useRef, useState } from '../vendor.js';
import { callSettings, currentScope, PDC, RT, S } from '../app.js';
import { threadScopeKey } from './sessions.js';

// WP-91101: internal boot jobs (project open, index build, model-server check)
// are infrastructure work, never an active LLM chat run. The composer must not
// become a Stop button, the header must not print "job title…", and Escape
// must not stop the shell while they run.
const INTERNAL_BOOT_KINDS = ['project', 'index', 'check', 'open'];
export function isInternalBootJob(j) {
  return !!j && typeof j === 'object'
    && (j.internal_boot === true
      || INTERNAL_BOOT_KINDS.indexOf(String(j.kind || '').toLowerCase()) >= 0);
}
// Project-open progress, merged from the dedicated `project_open` state dict
// (WP-91101 Slice 1B-1) and, as a fallback for older payloads, from the boot
// job's own progress/started fields. The bare `project_opening` boolean is
// NOT a trigger: on the current backend it also means "root open, no model
// config" (a steady state), so trusting it alone would park the bar forever.
export function projectOpenInfo() {
  const s = S.status || {};
  const po = (s.project_open && typeof s.project_open === 'object' && !Array.isArray(s.project_open))
    ? s.project_open : null;
  const j = s.job || null;
  const bootJob = isInternalBootJob(j) ? j : null;
  if (!po && !bootJob) return null;
  if (po && po.active === false && !bootJob) return null;
  const prog = (bootJob && bootJob.progress && typeof bootJob.progress === 'object' && !Array.isArray(bootJob.progress))
    ? bootJob.progress : null;
  const num = (v) => (Number(v) || 0);
  const usePo = !!(po && po.active !== false);
  return {
    phase: String((usePo && po.phase) || (prog && (prog.phase || prog.step)) || (po && po.phase) || '').trim().toLowerCase(),
    label: String((usePo && po.label) || (prog && (prog.label || prog.message)) || '').trim(),
    started: num((usePo && po.started) || (bootJob && (bootJob.started_at || bootJob.started))),
    heartbeat: num((usePo && po.heartbeat) || (prog && prog.heartbeat)),
    hasHeartbeat: num((usePo && po.heartbeat) || (prog && prog.heartbeat)) > 0,
    internalBoot: !!bootJob,
    source: usePo ? 'project_open' : 'job',
  };
}
export function projectOpenActive() { return !!projectOpenInfo(); }
const PROJECT_OPEN_PHASE_KEYS = {
  loading_config: ['gui.project_opening.phase_loading_config', 'Loading configuration\u2026'],
  loading_index: ['gui.project_opening.phase_loading_index', 'Loading index\u2026'],
  checking_git: ['gui.project_opening.phase_checking_git', 'Checking Git\u2026'],
  security_scan: ['gui.project_opening.phase_security_scan', 'Running security scan\u2026'],
  ready: ['gui.project_opening.phase_ready', 'Project ready'],
};
export function projectOpenPhaseLabel(phase) {
  const def = PROJECT_OPEN_PHASE_KEYS[String(phase || '').trim().toLowerCase()];
  if (def) return PDC.t(def[0], null, def[1]);
  const info = projectOpenInfo();
  return (info && info.label)
    || PDC.t('gui.project_opening.title', null, 'Opening project\u2026');
}
// WP-91101: calm, non-blocking project-open indicator. A slim banner (never a
// full-screen overlay) so Settings, tabs, modals and the Security Acknowledge
// stay clickable while the project opens; pointer-events:none guarantees it
// can never swallow a click aimed at a control underneath it.
const PROJECT_OPEN_STEPS = ['loading_config', 'loading_index', 'checking_git', 'security_scan'];
export function ProjectOpenBar() {
  const info = projectOpenInfo();
  const active = !!info;
  const [, tick] = useState(0);
  useEffect(() => {
    if (!active) return undefined;
    const id = setInterval(() => tick((x) => x + 1), 1000);
    return () => clearInterval(id);
  }, [active, info && info.started, info && info.heartbeat]);
  if (!active) return null;
  const now = Date.now() / 1000;
  const elapsed = info.started ? Math.max(0, Math.floor(now - info.started)) : 0;
  const hbAge = info.hasHeartbeat ? Math.max(0, Math.round(now - info.heartbeat)) : null;
  const stalled = hbAge !== null && hbAge > 5;
  const stepIdx = PROJECT_OPEN_STEPS.indexOf(info.phase);
  const title = PDC.t('gui.project_opening.title', null, 'Opening project\u2026');
  const phaseLabel = projectOpenPhaseLabel(info.phase);
  const liveness = hbAge === null
    ? (elapsed ? PDC.t('gui.project_opening.elapsed', { secs: elapsed }, elapsed + 's elapsed') : '')
    : stalled ? PDC.t('gui.project_opening.still_working', null, 'Still working\u2026')
    : PDC.t('gui.project_opening.alive', { secs: hbAge }, 'Starting up\u2026 alive ' + hbAge + 's ago');
  return html`
    <div class="project-open-bar" id="projectOpenBar" role="status" aria-live="polite" data-stalled=${stalled ? '1' : '0'}>
      <span class="po-dots" aria-hidden="true">
        ${PROJECT_OPEN_STEPS.map((p, i) => html`
          <i key=${p} class=${'po-dot' + (i < stepIdx ? ' done' : '') + (i === stepIdx ? ' now' : '')}></i>`)}
      </span>
      <span class="po-label grow"><b>${title}</b>${phaseLabel && phaseLabel !== title ? ' \u00B7 ' + phaseLabel : ''}${stepIdx >= 0
        ? ' \u00B7 ' + PDC.t('gui.project_opening.step_of', { step: stepIdx + 1, total: PROJECT_OPEN_STEPS.length },
          'step ' + (stepIdx + 1) + '/' + PROJECT_OPEN_STEPS.length) : ''}</span>
      ${liveness ? html`<span class="po-heartbeat" id="projectOpenHeartbeat">${liveness}</span>` : null}
      <span class="po-bar-track" aria-hidden="true"><i class="po-bar-fill"></i></span>
    </div>`;
}

// WP-9801: execution-loop labels, tooltips and the reusable loop pill.
const LOOP_MODE_FALLBACKS = {
  auto: 'Auto (recommended)',
  two_phase: 'Two-Phase',
  interleaved: 'Interleaved',
  direct: 'Direct',
  micro_step: 'Micro-Step',
  deep_refactor: 'Deep Refactor',
};
const LOOP_MODE_TIPS = {
  auto: 'Auto (recommended): reads the measured model, context window and task shape, then picks the loop deterministically.',
  two_phase: 'Two-Phase: gathers the context first, then answers or edits from it.',
  interleaved: 'Interleaved: one agentic read/edit/test conversation.',
  direct: 'Direct: minimal read/edit/verify for a bounded single-file task.',
  micro_step: 'Micro-Step: single-file ratchet for small or tight-context models, with static checks after each edit.',
  deep_refactor: 'Deep Refactor: discovery, impact map, staged patchset and full verification for multi-file changes.',
};
function loopModeKey(mode) {
  const k = String(mode || 'auto').trim().toLowerCase();
  return LOOP_MODE_FALLBACKS.hasOwnProperty(k) ? k : 'auto';
}
function loopModeLabel(mode) {
  const k = loopModeKey(mode);
  return PDC.t('gui.loop.mode.' + k, null, LOOP_MODE_FALLBACKS[k]);
}
function loopModeTip(mode) {
  const k = loopModeKey(mode);
  return PDC.t('gui.loop.mode_tip.' + k, null, LOOP_MODE_TIPS[k]);
}
// The run-header loop pill: shows the effective loop with the exact selector
// rationale in the tooltip when a `loop_selected` event arrived this run.
export function loopPill(s, live) {
  if (!s) return null;
  const configured = String(s.execution_mode || 'auto').trim().toLowerCase();
  const effective = String(s.resolved_execution_mode || '').trim().toLowerCase()
    || loopModeKey(configured);
  const why = live && String(live.rationale || '').trim();
  const shown = loopModeLabel(why ? (live.mode || live.selected_loop || effective) : effective);
  const override = !!(live && (live.override_applied
    || (why && String(why).indexOf('explicit override') === 0)));
  const tip = why
    ? PDC.t('gui.loop.pill_reason', { mode: shown, reason: why },
        'Execution loop: {mode} \u2014 {reason}')
    : PDC.t('gui.loop.pill_title', { mode: shown, tip: loopModeTip(effective) },
        'Execution loop: {mode} \u2014 {tip}');
  return html`<span class="chip loop-chip" id="loopChip"
      title=${tip}
      onClick=${() => callSettings({ tab: 'all', search: 'execution_mode' })}>
    <b>${PDC.t('gui.loop.pill', null, 'Loop')}:</b>
    <span class="tag">${shown}</span>
    ${override ? html`<span class="tag warn">${PDC.t('gui.loop.override', null, 'manual override')}</span>` : null}
  </span>`;
}

function request(state, kind, payload) {
  const id = Array.from(crypto.getRandomValues(new Uint32Array(4))).join('-');
  return { kind, payload, command_id: id, root_task_id: state.root_task_id,
    attempt_id: state.attempt_id, revision: state.revision, expected_version: state.version };
}

export function composerControl(kind, payload) {
  const view = RT.runControls;
  if (!view || !view.current()) return null;
  return view.submit(kind, payload);
}

function controlKey(state) {
  return JSON.stringify([state.root_task_id, state.attempt_id, state.revision, state.version]);
}

// History spans turns. Only the owner's current pending IDs describe work
// still waiting at a boundary; an applied pause can settle without a new version.
function liveCommands(state, active) {
  return state.commands.filter(c =>
    (c.root_task_id == null || c.root_task_id === state.root_task_id) &&
    (c.attempt_id == null || c.attempt_id === state.attempt_id) &&
    (c.revision == null || JSON.stringify(c.revision) === JSON.stringify(state.revision)) &&
    (c.version == null || c.version === state.version) &&
    (c.status !== 'pending_boundary' || (active && !state.fenced && !state.cancelled &&
      (state.in_flight || state.paused || state.safe_step === false) &&
      state.pending.includes(c.command_id) &&
      (c.kind !== 'pause' || (state.in_flight && !state.paused)))));
}

function describe(value) {
  if (Array.isArray(value)) return value.map(describe).join(' · ') || 'None';
  if (value && typeof value === 'object') return Object.entries(value)
    .filter(([, v]) => v !== '' && v != null)
    .map(([key, v]) => key.replace(/_/g, ' ') + ': ' + describe(v)).join(' · ') || '—';
  return String(value ?? '—');
}

// WP-E's compatibility list contains both kinds. Never add it to the
// canonical lists (including when the owner explicitly reports zero).
function pendingDecisions(state, liveReview) {
  const legacy = state.pending_approvals || [];
  const isReview = row => row?.kind === 'review' || !!row?.review_id ||
    (typeof row === 'string' && /^review\b/i.test(row));
  let reviews = state.pending_reviews ?? state.pending_review_ids ?? legacy.filter(isReview);
  let reviewCount = state.pending_review_count ?? reviews.length;
  // The local GUI bridge still passes "Review <id>" rather than a queue.
  // Only promote a marker confirmed by this conversation's live state.
  if (!reviewCount && liveReview?.pending && legacy.includes(`Review ${liveReview.id}`)) {
    reviews = [{ review_id: liveReview.review_id || liveReview.id, task: liveReview.task }];
    reviewCount = 1;
  }
  const permissions = state.pending_permissions ?? state.pending_permission_ids ??
    legacy.filter(row => !isReview(row));
  return { reviews, permissions, reviewCount,
    permissionCount: state.pending_permission_count ?? permissions.length };
}

function Details({ state, decisions }) {
  const comparison = state.comparison;
  const { reviews, permissions, reviewCount, permissionCount } = decisions;
  return html`
    <div><b>Progress</b> · ${describe(state.progress)}</div>
    <div><b>Context</b> · ${describe(state.context)}</div>
    <div><b>Pending reviews (${reviewCount})</b> · ${describe(reviews)}</div>
    <div><b>Pending permissions (${permissionCount})</b> · ${describe(permissions)}</div>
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
  const [ack, setAck] = useState(null);
  const refresh = useRef(null);
  const pending = useRef(null);
  const latest = useRef(null);
  const path = agent ? '/api/agents/' + encodeURIComponent(agent) + '/control' : '/api/control';
  const sid = S.activeSessionId, epoch = RT.sessionEpoch;
  const thread = threadScopeKey(currentScope());
  const current = () => epoch === RT.sessionEpoch && sid === S.activeSessionId &&
    (!!agent || (thread === threadScopeKey(currentScope()) && turn === (S.status.job?.id ?? null)));
  useEffect(() => {
    let closed = false, seq = 0, timer;
    async function load() {
      clearTimeout(timer);
      const stamp = ++seq;
      try {
        const reply = await PDC.api(agent ? path : path + '/snapshot');
        if (closed || stamp !== seq || !current()) return;
        if (reply.control) {
          latest.current = controlKey(reply.control);
          setAck(prev => prev?.scope === latest.current ? prev : null);
          update(reply.control);
          setError('');
        } else if (reply._status === 404) {
          latest.current = null;
          update(null);
          setAck(null);
        } else setError(reply.detail || 'Controls unavailable');
      } catch (_) {
        if (!closed && current()) setError('Reconnecting…');
      } finally {
        if (!closed && stamp === seq && current() && (turn || open || agent))
          timer = setTimeout(load, 1500);
      }
    }
    refresh.current = load;
    load();
    return () => { closed = true; clearTimeout(timer); refresh.current = null; };
  }, [path, turn, open, epoch, sid, S.status.profile, S.connLost,
      S.status.review?.pending, S.status.pending_permission?.id]);

  async function submit(kind, payload = {}) {
    if (!current() || !state || busy || !refresh.current || latest.current !== controlKey(state))
      return { ok: false, detail: 'Refresh session controls' };
    const scope = controlKey(state);
    // Keep the exact command across a lost acknowledgment. A changed action
    // always gets a fresh id, even if the previous one is still pending.
    const key = JSON.stringify([path, state.root_task_id, state.attempt_id, state.revision, kind, payload]);
    // A successful command rotates the version before its response arrives.
    // Replay its exact ID after a lost reply only if the owner still knows it.
    const previous = pending.current;
    if (!previous || previous.key !== key || (previous.body.expected_version !== state.version &&
        !state.commands.some(c => c.command_id === previous.body.command_id)))
      pending.current = { key, body: request(state, kind, payload) };
    setBusy(true);
    setAck(null);
    try {
      const reply = await PDC.api(path, pending.current.body);
      if (reply.status) pending.current = null;
      // Pending is rendered solely from the refreshed snapshot, never from a
      // delayed response that could arrive after the operation has settled.
      if (current() && latest.current === scope && reply.status !== 'pending_boundary') {
        setAck({ scope, text: [reply.status, reply.detail || reply.error].filter(Boolean).join(' · ') });
      }
      return reply;
    } catch (_) {
      if (current() && latest.current === scope)
        setError('No acknowledgment. Repeat the same command to check delivery.');
      return { ok: false };
    } finally {
      setBusy(false);
      if (current()) refresh.current?.();
    }
  }
  useEffect(() => {
    if (agent || !state) return;
    const view = { current, submit };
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
  const commands = liveCommands(state, turn || agent);
  const decisions = pendingDecisions(state, agent ? null : S.status.review);
  const waiting = commands.filter(c => c.status === 'pending_boundary');
  const status = ack && ack.scope === controlKey(state) ? ack.text
    : waiting.map(c => c.kind + ' · ' + c.status).join(' · ');
  const disabled = busy || state.fenced;
  return html`
    <div class="run-controls small-text">
      <div class="row" style="flex-wrap:wrap">
        <button class="small ghost" aria-expanded=${open} onClick=${() => setOpen(!open)}>
          ${open ? '▾' : '▸'} ${label} · ${state.boundary} · ${waiting.length} pending · ${state.queued} queued
          ${decisions.reviewCount ? ` · Reviews: ${decisions.reviewCount}` : ''}
          ${decisions.permissionCount ? ` · Permissions: ${decisions.permissionCount}` : ''}
        </button>
        ${agent ? html`
          <button class="small" disabled=${disabled} onClick=${prompt('steer', 'Steer now', text => ({ text }))}>Steer now</button>
          <button class="small" disabled=${disabled} onClick=${prompt('queue_next', 'Queue next', text => ({ text }))}>Queue next</button>` : null}
        ${turn || agent || state.paused ? html`
          <button class="small" disabled=${disabled || state.paused} onClick=${() => submit('pause')}>Pause</button>
          <button class="small" disabled=${disabled || !state.paused} onClick=${() => submit('resume')}>Resume</button>
          <button class="small danger" disabled=${disabled} onClick=${() => submit('cancel')}>Cancel</button>` : null}
        <span role="status">${error || status}</span>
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
        <${Details} state=${state} decisions=${decisions} />
        ${commands.slice(-5).reverse().map(c => html`<div key=${c.command_id}>${c.kind} · ${c.status} · ${c.detail}</div>`)}
      ` : null}
    </div>`;
}
