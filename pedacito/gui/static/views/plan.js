// pedacito gui view -- extracted from app.js; native ES module, no build.
// Shared state and actions live in ../app.js (one store, one PDC surface).
// Activity & plan panel, checklist and engine V2 telemetry.

import { html, useEffect, useMemo, useState } from '../vendor.js';
import { LiveStreamDrawer, PDC, RT, S, callSettings, consolidateSession, emit, job, resolveTerminalStatus, stop, stopButtonLabel, stopButtonTitle, useForceStopReady } from '../app.js';
import { UsageEvidence, usageCostText, usageFooterCostText } from './usage.js';
import { PanelHeadButtons } from './workspace.js';
import { liveTelemetryOf } from './workspace.js';

const planEdit = { current: null };
let planDiff = '';
let planBaseVersion = '';
let planBaseText = '';
let planConflict = null;
let planSaving = false;
// WP-9905A: the draft text is tracked on input, not read back from the DOM at
// save time. A view switch / popout can drop the textarea while
// `S.ui.planEditing` stays true; saving then must keep the user's edits (and
// never write an empty plan over the file on disk).
let planDraft = '';


function computeSha256Hex(text) {
  if (typeof crypto === 'undefined' || !crypto.subtle || typeof TextEncoder === 'undefined') {
    return Promise.resolve('');
  }
  try {
    const bytes = new TextEncoder().encode(String(text == null ? '' : text));
    return crypto.subtle.digest('SHA-256', bytes).then((buf) => (
      Array.from(new Uint8Array(buf)).map((b) => b.toString(16).padStart(2, '0')).join('')
    ), () => '');
  } catch (e) {
    return Promise.resolve('');
  }
}


function applyPlanPayload(j) {
  if (!j || typeof j !== 'object') return false;
  const prev = S.plan || {};
  const changed = j.path !== prev.path || j.text !== prev.text
    || !!j.exists !== !!prev.exists || j.mtime !== prev.mtime
    || (j.version || '') !== (prev.version || '');
  if (S.ui.planGenerating && j.exists) {
    const from = S.ui.planGenFrom;
    // The planner replaced the old checklist: stop the placeholder and show
    // the brand-new plan right away. `mtime` catches a rewrite whose text
    // happens to be identical.
    if (!from || j.path !== from.path || j.text !== from.text
        || (j.mtime && from.mtime && j.mtime !== from.mtime)) {
      S.ui.planGenerating = false;
      S.ui.planGenFrom = null;
    }
  }
  if (changed) {
    S.plan = j;
    if (!j.version && j.exists && typeof j.text === 'string') {
      const targetText = j.text;
      computeSha256Hex(targetText).then((hex) => {
        if (hex && S.plan === j && !S.plan.version && S.plan.text === targetText) {
          S.plan.version = hex;
        }
      });
    }
    emit();
  }
  return changed;
}


function loadPlan() {
  return PDC.api('/api/plan').then((j) => {
    if (j._status !== 200) return;
    applyPlanPayload(j);
  });
}


function loadPromptReport(force) {
  if (!S.status.root) {
    S.prompt.report = null;
    S.prompt.reports = [];
    S.prompt.diff = null;
    S.prompt.error = '';
    emit();
    return Promise.resolve();
  }
  if (S.prompt.loading && !force) return Promise.resolve();
  S.prompt.loading = true;
  emit();
  const parts = [];
  if (S.prompt.runId) parts.push('run_id=' + encodeURIComponent(S.prompt.runId));
  if (S.prompt.compare) parts.push('compare=' + encodeURIComponent(S.prompt.compare));
  const url = '/api/prompt/report' + (parts.length ? '?' + parts.join('&') : '');
  return PDC.api(url).then((j) => {
    S.prompt.loading = false;
    if (j._status !== 200 || !j.ok) {
      S.prompt.error = j.detail || 'Could not load the prompt report.';
      emit();
      return;
    }
    S.prompt.report = j.report || null;
    S.prompt.reports = j.reports || [];
    S.prompt.diff = j.diff || null;
    S.prompt.error = j.report ? '' : (j.detail || '');
    emit();
  }, () => {
    S.prompt.loading = false;
    S.prompt.error = 'Could not load the prompt report.';
    emit();
  });
}


function enterPlanEdit() {
  const p = S.plan || {};
  planConflict = null;
  planBaseText = p.text || '';
  planDraft = planBaseText;
  planBaseVersion = p.version || '';
  if (!planBaseVersion && p.exists && planBaseText) {
    const snapText = planBaseText;
    computeSha256Hex(snapText).then((hex) => {
      if (hex && S.ui.planEditing && !planBaseVersion && planBaseText === snapText) {
        planBaseVersion = hex;
      }
    });
  }
  S.ui.planEditing = true;
  emit();
}


function cancelPlanEdit() {
  planConflict = null;
  planDraft = '';
  S.ui.planEditing = false;
  emit();
}


function reloadPlanFromConflict() {
  if (!planConflict || planSaving) return;
  const diskText = planConflict.currentText || '';
  const diskVersion = planConflict.currentVersion || '';
  planBaseText = diskText;
  planBaseVersion = diskVersion;
  // WP-9905A: the tracked draft must follow the disk version too — the
  // ref/useEffect re-sync uses `planDraft`, so a stale user draft would
  // otherwise overwrite the reloaded disk text in the editor.
  planDraft = diskText;
  if (S.plan) {
    S.plan.text = diskText;
    if (diskVersion) S.plan.version = diskVersion;
  }
  if (planEdit.current) planEdit.current.value = diskText;
  planConflict = null;
  emit();
  loadPlan();
}


async function savePlan(opts) {
  if (planSaving) return;
  const text = planEdit.current ? planEdit.current.value : planDraft;
  if (planEdit.current == null && !planDraft && planBaseText) {
    // The editor element is gone (view switch / popout) and no draft was
    // ever typed: saving would wipe the plan on disk. Keep the pane in
    // edit mode and tell the user instead of destroying the file.
    PDC.toast(PDC.t('gui.plan.save_error', null, 'could not save'), true);
    return;
  }
  const forceOverwrite = !!(opts && opts.forceOverwrite);
  let expectedVersion = (forceOverwrite && planConflict && planConflict.currentVersion)
    ? planConflict.currentVersion
    : (planBaseVersion || (S.plan && S.plan.version) || '');
  if (!expectedVersion && !forceOverwrite && planBaseText) {
    expectedVersion = await computeSha256Hex(planBaseText);
  }
  const payload = { text: text };
  if (expectedVersion) {
    payload.version = expectedVersion;
    payload.expected_version = expectedVersion;
  }
  planSaving = true;
  emit();
  try {
    const j = await PDC.api('/api/plan', payload);
    if (j && j.ok) {
      planDiff = j.diff || '';
      planConflict = null;
      planDraft = '';
      planBaseVersion = j.version || '';
      planBaseText = text;
      if (j.plan) applyPlanPayload(j.plan);
      else if (S.plan) {
        S.plan.text = text;
        if (j.version) S.plan.version = j.version;
      }
      PDC.toast(PDC.t('gui.plan.saved', null,
        PDC.lang === 'es' ? 'Plan guardado.' : 'Plan saved.'));
      S.ui.planEditing = false;
      emit();
      loadPlan();
      return;
    }
    if (j && (j._status === 409 || j.stale) && j.stale) {
      const es = PDC.lang === 'es';
      const detail = j.detail || PDC.t('gui.plan.stale_conflict', null,
        es
          ? 'El plan cambi\u00f3 en disco desde que lo cargaste. Compara ambas versiones antes de guardar.'
          : 'The plan changed on disk since you loaded it. Compare both versions before saving.');
      planConflict = {
        detail: detail,
        currentVersion: j.current_version || '',
        expectedVersion: j.expected_version || expectedVersion || '',
        currentText: typeof j.current_text === 'string' ? j.current_text : ((S.plan && S.plan.text) || ''),
        submittedText: typeof j.submitted_text === 'string' ? j.submitted_text : text,
        showCompare: true,
      };
      S.ui.planEditing = true;
      PDC.toast(detail, true);
      return;
    }
    PDC.toast((j && j.detail) || PDC.t('gui.plan.save_error', null, 'could not save'), true);
  } catch (e) {
    PDC.toast(PDC.t('gui.plan.save_error', null, 'could not save'), true);
  } finally {
    planSaving = false;
    emit();
  }
}


function togglePlanMode() {
  const current = String((S.status || {}).permission_mode || 'ask');
  const mode = current === 'plan' ? 'code' : 'plan';
  PDC.api('/api/plan/toggle-mode', { mode: mode }).then((j) => {
    if (!j.ok) {
      PDC.toast(j.detail || PDC.t(
        'gui.plan.mode_error', null, 'Could not change permission mode.'), true);
      return;
    }
    S.status.permission_mode = j.permission_mode || mode;
    emit();
  });
}


function clearPlan() {
  PDC.api('/api/plan/clear', {}).then((j) => {
    if (j && j.ok) {
      planDiff = '';
      planConflict = null;
      planDraft = '';
      planBaseVersion = '';
      planBaseText = '';
      S.plan = { path: '', exists: false, text: '', tasks: [], mtime: 0 };
      if (S.status) S.status.plan_issues = [];
      S.ui.planEditing = false;
      PDC.toast(PDC.t('gui.plan.cleared', null, 'Plan cleared.'));
      emit();
      loadPlan();
    } else {
      PDC.toast((j && j.detail) || PDC.t('gui.plan.clear_error', null, 'Could not clear the plan.'), true);
    }
  }, () => {
    // WP-9905A: a transport failure (server restart, protect-config child
    // handoff) used to swallow the rejection silently — the button seemed
    // dead. Surface it and leave the pane usable.
    PDC.toast(PDC.t('gui.plan.clear_error', null, 'Could not clear the plan.'), true);
  });
}


function calChoicesTip(ch) {
  if (!ch) return '';
  const keys = ['arch_family', 'prompt_pack', 'answer_mode', 'best_of',
                'temperature', 'temperature_answer', 'context_tokens'];
  const bits = keys.filter((k) => ch[k] !== undefined && ch[k] !== null)
                   .map((k) => k + ': ' + ch[k]);
  return bits.length ? '\n' + bits.join('\n') : '';
}


function tuneTip() {
  const s = S.status || {};
  if (!s.auto_tune) return '';
  const src = (s.tuning_sources || {}).context_tokens;
  return '\nauto-tune: ' + PDC.fmtInt(s.context_tokens || 0) + ' context tokens, '
    + Number(s.timeout || 0).toFixed(0) + 's timeout, max_concurrency '
    + (s.max_concurrency || 0) + (src && src !== 'default' ? '\ncontext: ' + src : '');
}


function imageFailureDetail(cal) {
  if (!cal || typeof cal !== 'object' || Array.isArray(cal)) return '';
  const err = cal.image_error;
  if (err !== null && err !== undefined && String(err).trim()) return String(err);
  const notes = Array.isArray(cal.notes) ? cal.notes : [];
  for (let i = notes.length - 1; i >= 0; i -= 1) {
    const note = notes[i];
    if (note !== null && note !== undefined && String(note).trim()) return String(note);
  }
  return '';
}

function CalibrationBadge(props) {
  const s = S.status;
  const name = props.name || '';
  if (!name && !s.root) return null;
  const cal = (s.calibration || {})[name] || {};
  const openProfiles = () => callSettings({ tab: 'discovery' });
  if (cal.is_image_model) {
    const verified = !!(cal.calibrated && !cal.calibrated_stale && !cal.image_invalidated
      && cal.image_ok === true);
    const detail = verified ? '' : imageFailureDetail(cal);
    const lat = cal.image_latency_s ? ' (' + Number(cal.image_latency_s).toFixed(1) + 's)' : '';
    const badgeText = verified
      ? PDC.t('gui.cal.image_verified', { latency: lat }, '\uD83C\uDFA8 Image \u00B7 \u2713 Verified' + lat)
      : (detail
          ? PDC.t('gui.cal.image_badge', null, '\uD83C\uDFA8 Image') + ' \u00B7 \u2717'
          : PDC.t('gui.cal.image_badge', null, '\uD83C\uDFA8 Image'));
    const tip = verified
      ? PDC.t('gui.cal.image_verified_tip', { at: cal.calibrated_at || '' },
          'Image generation model \u2014 verified ' + (cal.calibrated_at || '') + '.\nClick to open Settings \u2192 Model discovery')
      : detail
        ? PDC.t('gui.cal.image_failed', { message: detail },
            '\uD83C\uDFA8 Image \u00B7 \u2717 Probe failed: ' + detail)
        : PDC.t('gui.cal.image_tip', null,
            'Image generation model \u2014 run Probe image to verify endpoint readiness.\nClick to open Settings \u2192 Model discovery');
    return html`<span class=${'chip cal-chip image' + (verified ? ' ok' : detail ? ' stale' : '')} id="calChip" onClick=${openProfiles}
      title=${tip}>
      <b>${badgeText}</b></span>`;
  }
  if (cal.is_hosted) {
    return html`<span class="chip cal-chip hosted" id="calChip"
      title=${'Hosted provider model \u2014 uses provider-table defaults automatically.\nCalibration disabled for hosted models.'}>
      <b>\u2601 Hosted API</b></span>`;
  }
  if (cal.calibrated && !cal.calibrated_stale && cal.calibration_partial) {
    const counts = cal.calibration_counts || {};
    return html`<span class="chip cal-chip stale" id="calChip" onClick=${openProfiles}
      title=${`${counts.measured || 0} measured, ${counts.deferred || 0} deferred, ${counts.unavailable || 0} unavailable. Click to open Model discovery.`}>
      <b>Partial calibration</b></span>`;
  }
  if (cal.calibrated && !cal.calibrated_stale) {
    const age = cal.calibrated_age_days || 0;
    const ago = age <= 0 ? 'today' : age + 'd ago';
    return html`<span class="chip cal-chip ok" id="calChip" onClick=${openProfiles}
      title=${'Calibrated ' + (cal.calibrated_at || '') + '\nscore: '
        + (cal.score_measured === false ? 'not measured' : Number(cal.card_score || 0).toFixed(2)) + calChoicesTip(cal.card_choices)
        + tuneTip()
        + '\nClick to open Settings \u2192 Model discovery'}>
      <b>\u2713 Calibrated (${ago})</b></span>`;
  }
  if (cal.calibrated && cal.calibrated_stale) {
    return html`<span class="chip cal-chip stale" id="calChip" onClick=${openProfiles}
      title=${'The model card is older than 30 days (or from an older calibrate version).\nRe-calibrate to refresh the tuned defaults.'
        + tuneTip() + '\nClick to open Settings \u2192 Model discovery'}>
      <b>\u26A0 Calibration stale (${(cal.calibrated_age_days || 0) + 'd ago'})</b></span>`;
  }
  return html`<span class="chip cal-chip none" id="calChip" onClick=${openProfiles}
    title=${'No model card yet \u2014 calibrate to measure this model and tune its defaults.'
      + tuneTip() + '\nClick to open Settings \u2192 Model discovery'}>
    <b>\u25CB Not calibrated</b></span>`;
}


function LlmHeartbeat() {
  const call = S.status.llm_call;
  const started = call && call.started;
  const [, tick] = useState(0);
  useEffect(() => {
    if (!started) return undefined;
    const id = setInterval(() => tick((x) => x + 1), 1000);
    return () => clearInterval(id);
  }, [started]);
  if (!started) return null;
  const secs = Math.max(0, Math.floor(Date.now() / 1000 - started));
  const who = call.provider || 'The model';
  const model = call.model ? ' (' + call.model + ')' : '';
  return html`<span class="llm-heartbeat" id="llmHeartbeat"
                    title=${'phase: ' + (call.phase || 'call')}>
    <i class="llm-pulse"></i>\u{1F9E0} ${who}${model} is thinking & generating... (${secs}s elapsed)</span>`;
}


function TelemetryBar({ children }) {
  const s = S.status;
  const [open, setOpen] = useState(false);
  const t = s.telemetry || {};
  const profile = s.profile || s.default_profile || s.model || '—';
  const pending = s.pending_permission || s.review?.pending;
  // WP-9805B retry: core.py's engine() always supplies a phase ("idle" on a
  // fresh session), so a truthy raw "idle" must not print lowercase English.
  // Empty/idle engine phases normalize to the localized "Idle · ready".
  const enginePhase = String(s.engine?.phase || '').trim().toLowerCase();
  const idleReady = PDC.t('gui.phase.idle_ready', null, 'Idle \u00b7 ready');
  const phase = pending ? PDC.t('gui.approval', null, 'Approval')
    : s.job ? (enginePhase && enginePhase !== 'idle'
      ? enginePhase : (s.job.kind || 'Running'))
    : s.terminal_status || RT.lastEndedJob ? resolveTerminalStatus(s, null)
    : enginePhase && enginePhase !== 'idle' ? enginePhase : idleReady;
  const pct = Number(t.context_utilization_pct || 0);
  const heat = pct > 85 ? 'hot' : pct >= 70 ? 'warm' : 'cool';
  const role = t.active_model_role || {};
  const activeName = role.profile || role.model || s.model || '\u2014';
  const activeTag = role.specialty || role.role || 'worker';
  const residents = Array.isArray(S.server_loaded_models)
    ? S.server_loaded_models.filter((m) => m != null && String(m).trim())
    : [];
  const multiResident = residents.length > 1;
  const u = s.usage || {};
  const mem = s.hardware_memory || s.memory || S.memory || null;
  const vram = (mem && mem.vram) || {};
  const ram = (mem && mem.ram) || {};
  const ttft = Number(t.ttft_s || 0);
  const prefill = Number(t.prefill_tok_per_sec || 0);
  const decode = Number(s.job?.live_tok_per_sec || t.decode_tok_per_sec || t.last_tok_per_s || 0);
  const cacheWrite = Number(t.cache_write_tokens != null ? t.cache_write_tokens : (u.cache_write_tokens || 0));
  const fmt1 = (n) => Number(n || 0).toFixed(1);
  const vramText = mem ? `${fmt1(vram.used_gb)} / ${fmt1(vram.total_gb)} GB` : '\u2014';
  const ramText = mem ? `${fmt1(ram.used_gb)} / ${fmt1(ram.total_gb)} GB` : '\u2014';
  const spend = usageCostText(s);
  // WP-9805B retry: cost_state_fields() always supplies the legacy placeholder
  // pair for a fresh client (session_cost_usd 0.0 + session_cost_display
  // "unknown"), so none of those three alone is usage data. Only show the
  // footer cost chip once real usage/cost evidence exists (a usage report, a
  // display value other than bare "unknown" — e.g. "$0.000000 [confirmed
  // zero]" / "[provisional]" — a non-zero legacy amount, or non-zero counts).
  const costDisplay = String(s.session_cost_display || '').trim();
  const hasUsageData = !!(s.usage_evidence
    || (costDisplay && costDisplay.toLowerCase() !== 'unknown')
    || (s.session_cost_usd != null
      && Number.isFinite(Number(s.session_cost_usd))
      && Number(s.session_cost_usd) !== 0)
    || (s.usage && (s.usage.calls || s.usage.tokens_in || s.usage.tokens_out)));
  const footerSpend = hasUsageData ? usageFooterCostText(s) : '';
  const usageReport = s.usage_evidence || null;
  const usageQuery = (usageReport?.identity?.query) || {};
  const usageScope = String(usageQuery.scope || '').toLowerCase() === 'tree'
    ? 'tree' : 'session';
  const usageRoot = usageScope === 'tree'
    ? String(usageQuery.root_task_id || '') : '';
  const hasCtx = !!t.context_tokens;
  // WP-91103B: the drawer carries the FULL live-telemetry breakdown while a
  // run streams (the footer ribbon stays compact). Reads the same shared
  // snapshot as the ribbon; a counter the backend never sent stays omitted.
  const ltDrawer = liveTelemetryOf();
  const liveRows = [];
  if (ltDrawer.hasData) {
    liveRows.push(html`
      <div><span class="muted">${PDC.t('gui.tele.live_breakdown', null, 'Live run')}</span>
        <b>${(ltDrawer.freshInput ? PDC.fmtTokens(ltDrawer.freshInput) + ' '
          + PDC.t('gui.tele.live_fresh', null, 'fresh') + ' \u00B7 ' : '')
        + PDC.fmtTokens(ltDrawer.input) + ' '
        + PDC.t('gui.tele.live_in', null, 'in') + ' \u00B7 '
        + PDC.fmtTokens(ltDrawer.output) + ' '
        + PDC.t('gui.tele.live_out', null, 'out')
        + (ltDrawer.reasoning ? ' \u00B7 ' + PDC.fmtTokens(ltDrawer.reasoning) + ' '
          + PDC.t('gui.tele.live_reasoning', null, 'reasoning') : '')}</b></div>`);
    if (ltDrawer.hasCacheWrite || ltDrawer.hasCacheHit) {
      liveRows.push(html`
        <div><span class="muted">${PDC.t('gui.tele.live_cache_row', null, 'Live cache')}</span>
          <b>${(ltDrawer.cacheWrite ? PDC.fmtTokens(ltDrawer.cacheWrite) + ' '
            + PDC.t('gui.tele.live_cache_write', null, 'c-write') : '')
          + (ltDrawer.cacheHit ? (ltDrawer.cacheWrite ? ' \u00B7 ' : '')
            + Math.round(ltDrawer.cacheHit) + '% '
            + PDC.t('gui.tele.live_cache_hit', null, 'hit') : '')}</b></div>`);
    }
    if (ltDrawer.hasCalls || ltDrawer.hasActiveSubs) {
      liveRows.push(html`
        <div><span class="muted">${PDC.t('gui.tele.live_calls_row', null, 'Calls / agents')}</span>
          <b>${(ltDrawer.calls ? PDC.fmtInt(ltDrawer.calls) + ' '
            + PDC.t('gui.tele.live_calls', null, 'calls') : '')
          + (ltDrawer.activeSubs ? (ltDrawer.calls ? ' \u00B7 ' : '')
            + ltDrawer.activeSubs + ' ' + PDC.t('gui.tele.live_agents', null, 'agents') : '')}</b></div>`);
    }
    if (ltDrawer.hasCtxPct || ltDrawer.hasTokPerSec) {
      liveRows.push(html`
        <div><span class="muted">${PDC.t('gui.tele.live_speed_row', null, 'Context / speed')}</span>
          <b>${(ltDrawer.ctxPct ? Math.round(ltDrawer.ctxPct) + '% '
            + PDC.t('gui.tele.live_ctx', null, 'ctx') : '')
          + (ltDrawer.tokPerSec ? (ltDrawer.ctxPct ? ' \u00B7 ' : '')
            + ltDrawer.tokPerSec.toFixed(1) + ' '
            + PDC.t('gui.tele.live_tok_s', null, 'tok/s') : '')}</b></div>`);
    }
    if (ltDrawer.priorSpend || ltDrawer.sessionCost) {
      liveRows.push(html`
        <div><span class="muted">${PDC.t('gui.tele.live_session_spend', null, 'Session spend (Resume)')}</span>
          <b>$${ltDrawer.shownInclusive.toFixed(4)}</b></div>`);
    }
  }
  const liveDrawerRows = liveRows.length ? html`${liveRows}` : null;
  const remaining = hasCtx ? Math.max(0, 100 - pct).toFixed(1) + '%'
    // WP-9805B: "Context — left" on a fresh session was ambiguous empty-state
    // copy; localized "Context ready" says the same thing without the dashes.
    : PDC.t('gui.tele.context_ready', null, 'ready');
  const drawer = html`
    <div class="tele-drawer" id="teleDrawer" hidden=${!open} tabIndex="0">
      ${children}
      <button id="consolidateBtn" class="small ghost" disabled=${!s.root}
              title=${PDC.t('gui.tele.consolidate_title', null, 'Compact this session into a handoff checkpoint; the next turn starts from it alone')}
              onClick=${consolidateSession}>${PDC.t('gui.tele.consolidate', null, 'Consolidate Session')}</button>
      ${s.cache_ttl && s.cache_ttl.state !== 'local' ? html`<span id="costTtlChip">${s.cache_ttl.state} ${Math.round(s.cache_ttl.remaining_s || 0)}s · ${PDC.t('gui.agents', null, 'Agents')} $${Number(s.subagent_cost_usd || 0).toFixed(4)}</span>` : null}
      <div class="tele-grid">
        <div><span class="muted">${PDC.t('gui.tele.last_turn', null, 'Last turn')}</span><b>${PDC.fmtInt(t.last_prompt_tokens)} in / ${PDC.fmtInt(t.last_completion_tokens)} out</b></div>
        <div><span class="muted">${PDC.t('gui.tele.last_turn_total', null, 'Last turn total')}</span><b>${PDC.fmtInt(t.last_total_tokens)} tokens \u00B7 ${PDC.fmtInt(t.last_reasoning_tokens)} reasoning</b></div>
        <div><span class="muted">${PDC.t('gui.tele.ttft', null, 'TTFT / Latency')}</span><b>${ttft > 0 ? fmt1(ttft) + 's' : '\u2014'} \u00B7 ${fmt1(t.last_elapsed_s)}s</b></div>
        <div><span class="muted">${PDC.t('gui.tele.prefill_decode', null, 'Prefill / Decode')}</span><b>${prefill > 0 ? fmt1(prefill) : '\u2014'} / ${fmt1(decode)} tok/s (avg ${fmt1(t.avg_tok_per_s)})</b></div>
        <div><span class="muted">${PDC.t('gui.tele.context_window', null, 'Context window')}</span><b>${PDC.fmtInt(t.context_tokens)} tokens (${s.context_origin || 'default'})</b></div>
        <div><span class="muted">${PDC.t('gui.tele.session', null, 'Session')}</span><b>${PDC.fmtInt(u.calls)} calls \u00B7 ${PDC.fmtTokens(u.tokens_in)} in / ${PDC.fmtTokens(u.tokens_out)} out \u00B7 ${Math.round(u.seconds || 0)}s</b></div>
        <div><span class="muted">${PDC.t('gui.tele.session_total', null, 'Session total')}</span><b>${PDC.fmtInt(t.session_total_tokens)} tokens \u00B7 ${PDC.fmtInt(t.session_reasoning_tokens)} reasoning</b></div>
        <div><span class="muted">${PDC.t('gui.tele.kv_cache', null, 'KV cache hit / write')}</span><b>${fmt1(t.cache_hit_pct)}% \u00B7 ${PDC.fmtTokens(cacheWrite)} write</b></div>
        ${liveDrawerRows}
        <div><span class="muted">${PDC.t('gui.tele.vram_ram', null, 'GPU VRAM / System RAM')}</span><b>${vramText} \u00B7 ${ramText}</b></div>
        <div><span class="muted">${PDC.t('gui.tele.folds', null, 'Context folds')}</span><b>${s.folds || 0}</b></div>
        <div><span class="muted">${PDC.t('gui.tele.cost', null, 'Cost')}</span><b>${spend}</b></div>
        <div><span class="muted">${PDC.t('gui.tele.provider', null, 'Provider')}</span><b>${t.provider || '\u2014'}</b></div>
        <div><span class="muted">${PDC.t('gui.tele.active_model', null, 'Active model')}</span><b>${activeName} (${activeTag})</b></div>
        <div><span class="muted">${PDC.t('gui.tele.orchestrator', null, 'Orchestrator')}</span><b>${s.planner_profile || '\u2014'}</b></div>
        ${s.scout_profile ? html`<div><span class="muted">${PDC.t('gui.tele.scout', null, 'Scout')}</span><b>${s.scout_profile}</b></div>` : null}
        ${multiResident ? html`<div><span class="muted">${PDC.t('gui.tele.resident', null, 'Resident models')}</span><b>${residents.join(', ')}</b></div>` : null}
      </div>
      <${UsageEvidence} report=${usageReport} compact=${true}
        sessionId=${s.active_thread_store_id || s.session_id}
        scope=${usageScope} rootTaskId=${usageRoot} active=${open} />
    </div>`;
  return html`
    <footer id="telemetryBar" class=${open ? 'open' : ''}>
      <button class="tele-row" aria-expanded=${open} aria-controls="teleDrawer" onClick=${() => setOpen(!open)}
           title=${PDC.t('gui.tele.toggle_title', { action: open ? PDC.t('gui.collapse', null, 'collapse') : PDC.t('gui.expand', null, 'expand') }, 'Live model telemetry')}>
        <span class=${'tele-bar ' + heat} title=${PDC.t('gui.tele.ctx_util', { pct: pct }, 'context utilization ' + pct + '%')}>
          <i style=${'width:' + Math.max(0, Math.min(100, pct)) + '%'}></i>
        </span>
        <span class="tele-item"><span class="tele-label">${PDC.t('gui.tele.context', null, 'Context')} </span><b>${remaining}</b>${hasCtx ? ' ' + PDC.t('gui.tele.left', null, 'left') : ''}</span>
        <span class="tele-item tele-profile" title=${profile}>${profile}</span>
        <span class="tele-item tele-state" title=${phase}>${phase}</span>
        ${footerSpend ? html`<span class="tele-item tele-cost" title=${spend}>${footerSpend}</span>` : null}
        <i class="tele-caret">${open ? '▾' : '▴'}</i>
      </button>
      ${drawer}
    </footer>`;
}


function actParts(a) {                 // "app.py L12-40" -> file + line badges
  const d = String(a.detail || '');
  const m = /^(.+?)\s+L(\d+)\s*-\s*(\d+)(.*)$/.exec(d);
  if (m) {
    return [html`<span key="f" class="tx">${m[1]}</span>`,
            html`<span key="l" class="aline">L${m[2]}-${m[3]}</span>`,
            m[4].trim() ? html`<span key="r" class="tx2">${m[4].trim()}</span>` : null];
  }
  return [html`<span key="f" class="tx">${d}</span>`];
}


function ilvBrief(args) {
  if (!args || typeof args !== 'object') return '';
  const v = args.file || args.path || args.pattern || args.command || args.query || '';
  return String(v).slice(0, 80);
}


function InterleavedFeed({ items }) {
  const cards = [];
  const byId = {};
  for (const e of items) {
    if (e.kind === 'tool_call') {
      const c = { kind: 'tool', name: e.name, id: e.id, args: e.args,
                  turn: e.turn, pending: true };
      if (e.id) byId[e.id] = c;
      cards.push(c);
    } else if (e.kind === 'tool_result') {
      const c = e.id && byId[e.id];
      if (c) Object.assign(c, { ok: e.ok, preview: e.preview, chars: e.chars,
                                gate_errors: e.gate_errors, pending: false });
      else cards.push({ kind: 'tool', name: e.name, id: e.id, ok: e.ok,
                        preview: e.preview, chars: e.chars,
                        gate_errors: e.gate_errors, turn: e.turn, pending: false });
    } else if (e.kind === 'edit_staged' || e.kind === 'gate_error'
               || e.kind === 'finish' || e.kind === 'interleaved_turn') {
      cards.push({ ...e, kind: e.kind === 'edit_staged' ? 'edit'
                   : e.kind === 'gate_error' ? 'gate'
                   : e.kind === 'interleaved_turn' ? 'turn' : 'finish' });
    }
  }
  if (!cards.length) return null;
  return html`
    <div class="eng-sec ilv-sec">
      <b>${PDC.t('gui.activity.interleaved', null, 'Interleaved run')}</b>
      <div class="ilv">
        ${cards.map((c, i) => {
          if (c.kind === 'turn') {
            const names = Array.isArray(c.calls) ? c.calls : [];
            return html`<div key=${i} class="ilv-turn">
              ${PDC.t('gui.activity.turn', null, 'turn')} ${c.turn}
              ${names.length ? ' \u00B7 ' + names.join(', ') : ''}
              ${c.note ? html`<span class="ilv-note">${c.note}</span>` : null}</div>`;
          }
          if (c.kind === 'tool') return html`
            <details key=${i} class=${'ilv-card' + (c.pending ? ' pending' : (c.ok === false ? ' bad' : ' ok'))}>
              <summary>
                <span class="ilv-name">${c.name}</span>
                <span class="ilv-args">${ilvBrief(c.args)}</span>
                <span class=${'ilv-state' + (c.pending ? ' pending' : (c.ok === false ? ' bad' : ''))}>
                  ${c.pending ? '\u2026' : (c.ok === false ? '\u2717' : '\u2713')}</span>
              </summary>
              ${c.preview ? html`<pre class="ilv-pre">${c.preview}</pre>` : null}
              ${c.gate_errors ? html`<div class="ilv-gates">${c.gate_errors} ${PDC.t('gui.activity.gate_errors', null, 'gate error(s)')}</div>` : null}
            </details>`;
          if (c.kind === 'edit') return html`
            <details key=${i} class=${'ilv-card edit' + (c.applied ? ' ok' : '')}>
              <summary>
                <span class="ilv-name">${c.deleted ? PDC.t('gui.activity.delete', null, 'delete') : PDC.t('gui.activity.edit', null, 'edit')}</span>
                <span class="ilv-args">${c.file}</span>
                <span class="ilv-diffstat">+${c.added || 0} \u2212${c.removed || 0}</span>
                <span class="ilv-state">${c.applied ? PDC.t('gui.activity.applied', null, 'applied') : PDC.t('gui.activity.staged', null, 'staged')}</span>
              </summary>
              ${c.message ? html`<div class="ilv-msg">${c.message}</div>` : null}
              ${c.diff ? html`<pre class="ilv-pre diff">${c.diff}</pre>` : null}
            </details>`;
          if (c.kind === 'gate') return html`
            <details key=${i} class="ilv-card bad" open>
              <summary>
                <span class="ilv-name">${PDC.t('gui.activity.gate_error', null, 'gate error')}</span>
                <span class="ilv-args">${c.file}</span>
              </summary>
              <div class="ilv-msg">${c.gate ? c.gate + ': ' : ''}${c.message}${c.rolled_back ? ' (' + PDC.t('gui.activity.rolled_back', null, 'rolled back') + ')' : ''}</div>
            </details>`;
          if (c.kind === 'finish') {
            const cTerm = String(c.terminal_status || '').toLowerCase();
            const cBad = !c.ok || ['failed', 'error', 'cancelled', 'canceled', 'stopped', 'partial', 'blocked'].indexOf(cTerm) >= 0;
            const cLabel = !cBad
              ? PDC.t('gui.activity.finish_ok', null, 'Finished')
              : (cTerm === 'failed' || cTerm === 'error'
                  ? PDC.t('gui.activity.finish_failed', null, PDC.lang === 'es' ? 'Fallido' : 'Failed')
                  : cTerm === 'partial'
                    ? PDC.t('gui.activity.finish_partial', null, PDC.lang === 'es' ? 'Parcial' : 'Partial')
                    : cTerm === 'blocked'
                      ? PDC.t('gui.activity.finish_blocked', null, PDC.lang === 'es' ? 'Bloqueado' : 'Blocked')
                      : PDC.t('gui.activity.finish_bad', null, 'Stopped'));
            return html`
            <div key=${i} class=${'ilv-card finish ' + (cBad ? 'bad' : 'ok')}>
              <b>${cLabel} \u00B7 ${c.stop_reason}</b>
              ${c.summary ? html`<div class="ilv-msg">${c.summary}</div>` : null}
              <div class="ilv-meta">${c.turns || 0} ${PDC.t('gui.activity.turns', null, 'turns')} \u00B7 ${c.tool_calls || 0} ${PDC.t('gui.activity.tool_calls', null, 'tool calls')}${c.changed_files && c.changed_files.length ? ' \u00B7 ' + c.changed_files.join(', ') : ''}</div>
              ${c.error ? html`<div class="ilv-msg bad">${c.error}</div>` : null}
              <div class="ilv-meta"><button class="small ghost" onClick=${() => PDC.openDebugReport && PDC.openDebugReport()}
                title=${PDC.t('gui.debug_report.button_title', null, 'build a redacted report to copy or save yourself; nothing is sent')}>${PDC.t('gui.debug_report.button', null, 'Debug Report')}</button></div>
            </div>`;
          }
          return null;
        })}
      </div>
    </div>`;
}


function ActivityPane() {
  const s = S.status, j = s.job, eng = s.engine || {};
  const forceStopReady = useForceStopReady(j);
  const lastActivity = useMemo(() => {
    for (let i = S.msgs.length - 1; i >= 0; i--) {
      const m = S.msgs[i];
      if (m.role === 'activity' && (!j || m.job === j.id)) return m;
    }
    return null;
  }, [S.msgTick, j && j.id]);
  const lastStream = useMemo(() => {
    for (let i = S.msgs.length - 1; i >= 0; i--) {
      const m = S.msgs[i];
      if (m.role === 'stream' && j && m.job === j.id) return m;
    }
    return null;
  }, [S.msgTick, j && j.id]);
  const lines = (lastActivity && lastActivity.text ? lastActivity.text.split('\n') : []);
  const [history, setHistory] = useState(false);
  const acts = (eng.actions || []).slice().reverse();
  const next = S.plan.tasks?.find((task) => task.status === 'todo');
  const reqs = eng.requirements || [];
  const rawPhase = eng.phase || (j ? 'gather' : 'idle');
  const termStatus = (!j && (rawPhase === 'done' || s.terminal_status || RT.lastEndedJob))
    ? resolveTerminalStatus(s, null)
    : '';
  const phase = (termStatus && termStatus !== 'done') ? termStatus : rawPhase;
  // WP-9805B retry: running/terminal phases keep their raw contract text
  // ("failed" etc. is pinned by stop-UI tests); the empty "idle" boilerplate
  // is localized instead of printing lowercase engine jargon.
  const phaseLabel = phase === 'idle'
    ? PDC.t('gui.phase.idle', null, 'Idle') : phase;
  const stopLabel = stopButtonLabel(j, forceStopReady);
  const stopTitle = stopButtonTitle(j, forceStopReady);
  return html`
    <section class="panel" id="activityPanel" data-expanded=${!!j || history}>
      <div class="panel-head">
        <h2>${PDC.t('gui.panel.activity', null, 'Activity')}</h2>
        ${!j ? html`<button class="small" aria-expanded=${history} aria-controls="activityBody" onClick=${() => setHistory(!history)}>${PDC.t('gui.history', null, 'History')} ${history ? '▾' : '▸'}</button>` : null}
        <span class="chip">
          <i class=${'dot ' + (j ? 'busy' : 'idle')}></i><b>${phaseLabel}</b></span>
        <span class="muted small-text grow" id="engCount">
          ${PDC.fmtInt(eng.calls || 0)} ${PDC.t('gui.calls', null, 'calls')} \u00B7 ${PDC.fmtInt(eng.steps || 0)} ${PDC.t('gui.steps', null, 'steps')}</span>
        <${PanelHeadButtons} name="activity" />
        ${j ? html`<button id="activityStopBtn" class=${forceStopReady ? 'small danger' : 'ghost small'} title=${stopTitle || null} disabled=${!!(j.cancelled && !forceStopReady)} onClick=${() => stop(forceStopReady)}>${stopLabel}</button>` : null}
      </div>
      ${s.pending_permission ? html`<strong class="pane-summary">${s.pending_permission.action_summary}</strong>` : null}
      ${j ? html`<div class="pane-summary">${acts.length ? html`${acts[0].tool} ${actParts(acts[0])}` : lines.at(-1) || j.kind}</div>` : null}
      ${next && !S.ui.planEditing ? html`<div class="pane-summary" title=${next.title}>${PDC.t('gui.plan.next', null, 'Next')}: ${next.title}</div>` : null}
      <div id="activityBody" hidden=${!j && !history}>
        <${LiveStreamDrawer} />
        <div class="eng-bar" title=${PDC.t('gui.activity.engine_title', null, 'Engine V2 state (during and after runs)')}>
          <span class=${'phase ' + phase}>${phaseLabel}</span>
          <span class="estat" title=${PDC.t('gui.activity.calls_title', null, 'model calls this session')}>${PDC.t('gui.calls', null, 'calls')}
            <b>${PDC.fmtInt(eng.calls || 0)}</b></span>
          <span class="estat" title=${PDC.t('gui.activity.step_title', null, 'gather steps in the last run')}>${PDC.t('gui.activity.step', null, 'step')}
            <b>${PDC.fmtInt(eng.steps || 0)}</b></span>
          <span class="estat" title=${PDC.t('gui.activity.spans_title', null, 'read spans recorded in the ledger')}>${PDC.t('gui.activity.read_spans', null, 'read spans')}
            <b>${PDC.fmtInt(eng.read_spans || 0)}</b></span>
          ${eng.specialist && eng.specialist.profile ? html`
            <span class="estat" title=${'specialist routed: ' + eng.specialist.profile
              + ' (' + (eng.specialist.model || '?') + ') for specialty \''
              + (eng.specialist.specialty || '?') + '\''}>${PDC.t('gui.activity.specialist', null, 'specialist')}
              <b>${eng.specialist.profile}</b></span>` : null}
        </div>
        <${InterleavedFeed} items=${eng.interleaved || []} />
        ${reqs.length ? html`
          <div class="eng-sec"><b>${PDC.t('gui.activity.req_ledger', null, 'Requirement ledger')}</b><ol class="reqs">
            ${reqs.map((rq, i) => html`
              <li key=${i} class="reqrow" title=${rq.text}>
                <span class=${'rq st-' + String(rq.state || 'UNLOCATED').toLowerCase()}>${rq.state}</span>
                <span class="tx">${rq.text}</span>
                <span class="muted small-text">${rq.reads || 0}r${rq.edits ? ' \u00B7 ' + rq.edits + 'e' : ''}${rq.anchors ? ' \u00B7 ' + rq.anchors + 'a' : ''}</span>
              </li>`)}
          </ol></div>` : null}
        ${acts.length ? html`
          <div class="eng-sec"><b>${PDC.t('gui.activity.recent_actions', null, 'Recent actions')}</b><ul class="acts">
            ${acts.map((a, i) => html`
              <li key=${i} class=${'actrow' + (a.ok === false ? ' bad' : '')}>
                <span class=${'atool k-' + String(a.tool || 'step').toLowerCase().replace(/[^a-z0-9-]+/g, '')}>${a.tool}</span>
                ${actParts(a)}</li>`)}
          </ul></div>` : null}
        ${lines.length ? html`<ol class="steps">
            ${lines.map((l, i) => html`<li key=${'l' + i}>
              <span class="tx">${l}</span></li>`)}
          </ol>` : (acts.length ? null : html`<div class="tip">${PDC.t('gui.activity.empty', null, 'No lookups yet \u2014 run something.')}</div>`)}
        ${lastStream && lastStream.text ? html`
          <div class="streamtail" title=${PDC.t('gui.activity.live_output', null, 'live model output')}><b>${lastStream.site || 'answer'}</b>
          <pre>${lastStream.text.slice(-2000)}</pre></div>` : null}
      </div>
    </section>`;
}


function planIssuesBanner() {
  const issues = (S.status && S.status.plan_issues) || [];
  if (!issues.length) return null;
  return html`
    <div class="plan-issues">
      <b>${PDC.t('gui.plan.issues_banner', { count: issues.length },
        'Plan check blocked execution (' + issues.length + ' error(s)):')}</b>
      <ul>
        ${issues.map((i, idx) => {
          const where = i.file ? (i.file + (i.symbol ? ':' + i.symbol : '')) : '';
          const prefix = i.task_index ? 'task ' + i.task_index + ': ' : '';
          return html`<li key=${idx}>${prefix}${where ? where + ': ' : ''}${i.message}</li>`;
        })}
      </ul>
    </div>`;
}


function PlanPane() {
  const p = S.plan;
  const tasks = p.tasks || [];
  const done = tasks.filter((t) => t.status === 'done').length;
  const openN = tasks.filter((t) => t.status === 'todo').length;
  const pct = tasks.length ? Math.round(100 * done / tasks.length) : 0;
  const s = S.status || {};
  const eng = s.engine || {};
  const j = job();
  const running = !!j;
  const rawPhase = eng.phase || (j ? 'gather' : 'idle');
  const termStatus = (!running && (rawPhase === 'done' || s.terminal_status || RT.lastEndedJob))
    ? resolveTerminalStatus(s, null) : '';
  const nonSuccessTerm = (termStatus && termStatus !== 'done') ? termStatus : '';
  const termLabel = nonSuccessTerm === 'failed'
    ? PDC.t('gui.phase.failed', null, PDC.lang === 'es' ? 'Fallido' : 'Failed')
    : nonSuccessTerm === 'cancelled'
      ? PDC.t('gui.phase.cancelled', null, PDC.lang === 'es' ? 'Detenido' : 'Stopped')
      : nonSuccessTerm === 'partial'
        ? PDC.t('gui.phase.partial', null, PDC.lang === 'es' ? 'Parcial' : 'Partial')
        : nonSuccessTerm === 'blocked'
          ? PDC.t('gui.phase.blocked', null, PDC.lang === 'es' ? 'Bloqueado' : 'Blocked')
          : '';
  const forceStopReady = useForceStopReady(j);
  const stopLabel = stopButtonLabel(j, forceStopReady);
  const stopTitle = stopButtonTitle(j, forceStopReady);
  const icons = { todo: '\u25CB', done: '\u2713', failed: '\u2717', skipped: '\u2013', unverified: '?' };
  useEffect(() => {
    if (S.ui.planEditing && planEdit.current) {
      planEdit.current.value = planDraft || p.text || '';
    }
  }, [S.ui.planEditing]);
  const [expanded, setExpanded] = useState(false);
  const showPlan = expanded || S.ui.planGenerating || S.ui.planEditing || !!s.plan_issues?.length;
  let firstTodo = true;
  const es = PDC.lang === 'es';
  const draftNow = planEdit.current ? planEdit.current.value : ((planConflict && planConflict.submittedText) || '');
  return html`
    <section class="panel" id="planPanel" data-expanded=${!!showPlan}>
      <div class="panel-head">
        <h2>${PDC.t('gui.panel.plan', null, 'Plan')}</h2>
        ${p.exists ? html`<button class="small" aria-label=${PDC.t('gui.panel.plan', null, 'Plan') + ' ' + done + '/' + tasks.length} aria-expanded=${!!showPlan} aria-controls="planBody" onClick=${() => setExpanded(!expanded)}>${done}/${tasks.length} ${showPlan ? '▾' : '▸'}</button>` : null}
        <button class="small" disabled=${running}
                onClick=${() => togglePlanMode()}>
          ${PDC.t(s.permission_mode === 'plan' ? 'gui.plan.mode_code' : 'gui.plan.mode_plan',
            null, s.permission_mode === 'plan' ? 'Code Mode' : 'Plan Mode')}</button>
        ${S.ui.planGenerating ? html`<span class="badge">${PDC.t('gui.plan.new_plan', null, 'new plan\u2026')}</span>`
          : null}
        ${nonSuccessTerm ? html`<span id="planTermBadge" class=${'phase ' + nonSuccessTerm}>${termLabel}</span>` : null}
        <span class="muted small-text grow mono" id="planPath">${p.exists ? p.path : ''}</span>
        <${PanelHeadButtons} name="plan" />
        ${p.exists && !S.ui.planGenerating ? html`
          <button class="small" id="planEditBtn" disabled=${planSaving}
                  onClick=${() => { if (S.ui.planEditing) cancelPlanEdit(); else enterPlanEdit(); }}>
            ${S.ui.planEditing ? PDC.t('common.cancel', null, 'Cancel') : PDC.t('gui.edit', null, 'Edit')}</button>
          ${S.ui.planEditing ? html`<button class="small primary" id="planSaveBtn" disabled=${planSaving} onClick=${() => savePlan()}>${planSaving ? PDC.t('gui.diff.saving', null, es ? 'Guardando\u2026' : 'Saving\u2026') : PDC.t('common.save', null, 'Save')}</button>` : null}
          <button class="small primary" disabled=${running || !openN} title=${PDC.t('gui.plan.run_title', null, 'run this plan now')}
                  onClick=${() => PDC.runPlan()}>${PDC.t('gui.run', null, 'Run')}</button>
          <button class="small" id="planClearBtn" disabled=${running} title=${PDC.t('gui.plan.clear_title', null, 'Archive and remove the active plan')}
                  onClick=${() => clearPlan()}>${PDC.t('gui.plan.clear', null, 'Clear Plan')}</button>` : null}
        ${j ? html`<button id="planStopBtn" class=${forceStopReady ? 'small danger' : 'ghost small'} title=${stopTitle || null} disabled=${!!(j.cancelled && !forceStopReady)} onClick=${() => stop(forceStopReady)}>${stopLabel}</button>` : null}
      </div>
      <div id="planBody" hidden=${S.ui.planEditing || !showPlan}>
        ${planDiff ? html`<details class="plan-diff"><summary>${PDC.t('gui.plan.diff', null, 'Plan revision diff')}</summary><pre>${planDiff}</pre></details>` : null}
        ${planIssuesBanner()}
        ${S.ui.planGenerating ? html`
          <div class="tip"><b>${PDC.t('gui.plan.generating', null, 'Generating new plan\u2026')}</b><br>${PDC.t('gui.plan.generating_desc', null, 'The previous checklist is complete; the planner is replacing it for this goal.')}</div>`
        : !p.exists ? html`
          <div class="tip">${PDC.t('gui.plan.empty', null, 'No plan yet. Use Auto to turn a goal into a checklist; its progress shows here as it runs.')}</div>` : html`
          <div class="muted small-text">${PDC.t('gui.plan.progress', { done: done, total: tasks.length }, done + ' of ' + tasks.length + ' tasks done')}</div>
          <div class="progress"><div style=${'width:' + pct + '%'}></div></div>
          ${tasks.map((t, i) => {
            const cur = t.status === 'todo' && firstTodo && running;
            if (t.status === 'todo') firstTodo = false;
            return html`<div key=${i} class=${'ptask ' + t.status + (cur ? ' current' : '')}>
              <span class="st">${cur ? '\u25B6' : (icons[t.status] || '\u25CB')}</span>
              <span>${t.title}</span></div>`;
          })}`}
      </div>
      ${S.ui.planEditing && planConflict ? html`
        <div class="review-conflict" id="planConflictBanner" role="alert"
             style="flex-direction:column;align-items:stretch;gap:6px;margin-bottom:6px">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap">
            <div>
              <b>${PDC.t('gui.plan.conflict_title', null, es ? 'Conflicto al guardar el plan' : 'Plan save conflict')}</b>
              <span> \u2014 ${planConflict.detail}</span>
              ${planConflict.expectedVersion || planConflict.currentVersion ? html`
                <span class="muted small-text mono" style="margin-left:6px">
                  (${planConflict.expectedVersion ? planConflict.expectedVersion.slice(0, 8) : '?'} \u2192 ${planConflict.currentVersion ? planConflict.currentVersion.slice(0, 8) : '?'})
                </span>` : null}
            </div>
            <div class="row" style="gap:6px;flex:none">
              <button type="button" class="small" id="planCompareBtn"
                      onClick=${() => { planConflict.showCompare = !planConflict.showCompare; emit(); }}>
                ${planConflict.showCompare
                  ? PDC.t('gui.plan.hide_compare', null, es ? 'Ocultar comparaci\u00f3n' : 'Hide comparison')
                  : PDC.t('gui.plan.compare', null, es ? 'Comparar' : 'Compare')}
              </button>
              <button type="button" class="small" id="planReloadDiskBtn" disabled=${planSaving}
                      onClick=${reloadPlanFromConflict}>
                \u21BB ${PDC.t('gui.plan.reload_disk', null, es ? 'Recargar disco' : 'Reload disk version')}
              </button>
              <button type="button" class="small danger" id="planOverwriteBtn" disabled=${planSaving}
                      onClick=${() => savePlan({ forceOverwrite: true })}>
                ${PDC.t('gui.plan.overwrite_draft', null, es ? 'Sobrescribir con mi borrador' : 'Overwrite with my draft')}
              </button>
            </div>
          </div>
          ${planConflict.showCompare ? html`
            <div id="planConflictCompare" style="display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:8px">
              <div style="border:1px solid var(--border);border-radius:5px;padding:6px;background:var(--surface)">
                <div class="muted small-text" style="margin-bottom:4px">
                  <b>${PDC.t('gui.plan.disk_version', null, es ? 'Versi\u00f3n en disco' : 'Disk version')}</b>
                </div>
                <pre id="planConflictDisk" class="mono small-text" style="margin:0;max-height:140px;overflow:auto;white-space:pre-wrap">${planConflict.currentText}</pre>
              </div>
              <div style="border:1px solid var(--border);border-radius:5px;padding:6px;background:var(--surface)">
                <div class="muted small-text" style="margin-bottom:4px">
                  <b>${PDC.t('gui.plan.your_draft', null, es ? 'Tu borrador' : 'Your draft')}</b>
                </div>
                <pre id="planConflictDraft" class="mono small-text" style="margin:0;max-height:140px;overflow:auto;white-space:pre-wrap">${draftNow}</pre>
              </div>
            </div>` : null}
        </div>` : null}
      <textarea id="planEdit" spellcheck="false" hidden=${!S.ui.planEditing}
                oninput=${(e) => { planDraft = e.target.value; }}
                ref=${(el) => {
                  planEdit.current = el;
                  if (el && S.ui.planEditing && el.value !== (planDraft || p.text || '')) {
                    el.value = planDraft || p.text || '';
                  }
                }}></textarea>
    </section>`;
}


export { planEdit, applyPlanPayload, loadPlan, loadPromptReport, savePlan, togglePlanMode, calChoicesTip, tuneTip, CalibrationBadge, LlmHeartbeat, TelemetryBar, actParts, ilvBrief, InterleavedFeed, ActivityPane, PlanPane };
