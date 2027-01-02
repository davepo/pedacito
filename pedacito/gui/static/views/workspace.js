// pedacito gui view -- Workspace panel tabs, live stream drawer, SSE transport,
// layout splitters, dropdown menus & workspace/thread/mode actions (extracted from app.js).
import { html, useEffect, useRef, useState } from '../vendor.js';
import {
  $, MODES, OPTS, PDC, RT, S, applyStatus, clearScopedDraft, currentScope, emit,
  eventsUrl, fireWebNotification, inputEl, job, loadPlan, loadPromptReport, lsSet,
  loadReview, openPreviewTab, opt, refreshState, scopeKey, send,
  setTitleAttention, switchGuiSession, writeDraft, writeUpdateDismissed,
} from '../app.js';
import { composerControl } from './controls.js';
import { isNewerVersion, stopGuiServer } from './dialogs.js';
import { syncPermissionModal } from './permission.js';
import { loadRunnerTargets } from './runner_drawer.js';
import { decide, loadCheckpoints } from './review.js';

const MAX_LIVE_DISPLAY = 32768;
const FORCE_STOP_DELAY_S = 2;

function isForceStopReady(j, nowSec) {
  if (!j || !j.cancelled) return false;
  const cancelledAt = Number(j.cancelled_at || 0);
  if (!cancelledAt) return true;
  const now = typeof nowSec === 'number' ? nowSec : (Date.now() / 1000);
  return (now - cancelledAt) >= FORCE_STOP_DELAY_S;
}

function useForceStopReady(j) {
  const [, setStopTick] = useState(0);
  const ready = isForceStopReady(j);
  const cancelledAt = j && j.cancelled ? Number(j.cancelled_at || 0) : 0;
  useEffect(() => {
    if (!j || !j.cancelled || ready) return undefined;
    const elapsedMs = cancelledAt > 0 ? Math.max(0, (Date.now() / 1000 - cancelledAt) * 1000) : 0;
    const waitMs = Math.max(50, Math.ceil(FORCE_STOP_DELAY_S * 1000 - elapsedMs) + 40);
    const id = setTimeout(() => setStopTick((x) => x + 1), waitMs);
    return () => clearTimeout(id);
  }, [j && j.id, j && j.cancelled, cancelledAt, ready]);
  return ready;
}

function stopButtonLabel(j, forceReady) {
  if (!j || !j.cancelled) return PDC.personaLabel('cancel', PDC.t('gui.stop', null, 'Stop'));
  return forceReady
    ? PDC.t('gui.force_stop', null, 'Force stop')
    : PDC.t('gui.stopping', null, 'Stopping\u2026');
}

function stopButtonTitle(j, forceReady) {
  if (!j || !j.cancelled) return PDC.picardTitle(PDC.t('gui.stop', null, 'Stop')) || '';
  return '';
}

function nonLlmPhaseLabel(kind) {
  const k = String(kind || '').toLowerCase();
  const es = PDC.lang === 'es';
  if (k === 'project') {
    return PDC.t('gui.live.phase_project', null,
      es ? 'Abriendo proyecto y actualizando \u00edndice\u2026' : 'Opening project & refreshing index...');
  }
  if (k === 'index') {
    return PDC.t('gui.live.phase_index', null,
      es ? 'Construyendo \u00edndice estructural\u2026' : 'Building structural index...');
  }
  if (k === 'check') {
    return PDC.t('gui.live.phase_check', null,
      es ? 'Comprobando servidor del modelo\u2026' : 'Checking model server...');
  }
  if (k === 'calibrate') {
    return PDC.t('gui.live.phase_calibrate', null,
      es ? 'Calibrando modelo\u2026' : 'Calibrating model...');
  }
  if (k === 'benchmark') {
    return PDC.t('gui.live.phase_benchmark', null,
      es ? 'Ejecutando benchmark\u2026' : 'Running benchmark...');
  }
  return '';
}

function pendingSubmitSignature(capturedScope, capturedRev, forceAuto, body) {
  const sigAttachments = (body.attachments || []).map((a) => (
    a && a.kind === 'image'
      ? { kind: a.kind, name: a.name, mime: a.mime, bytes: a.bytes, b64Len: (a.data_b64 || '').length, b64Head: (a.data_b64 || '').slice(0, 64) }
      : a
  ));
  return JSON.stringify({
    scope: scopeKey(capturedScope),
    rev: capturedRev,
    forceAuto: !!forceAuto,
    body: Object.assign({}, body, { attachments: sigAttachments }),
  });
}

function deliverSteer(text) {
  if (!text || S.ui.steeringBusy) return Promise.resolve(false);
  const capturedScope = currentScope();
  const capturedEpoch = RT.sessionEpoch;
  const capturedRev = RT.composerRev;
  S.ui.steeringBusy = true;
  emit();
  return (composerControl('steer', { text }) || PDC.api('/api/steer', { text: text })).then((r) => {
    if (r && r.ok) {
      if (RT.sessionEpoch === capturedEpoch && RT.composerRev === capturedRev) {
        clearScopedDraft(capturedScope);
        S.drafts[S.mode] = '';
        if (inputEl) inputEl.value = '';
      }
      S.ui.steerFailure = null;
      PDC.toast(r.detail || PDC.t('gui.composer.steer_delivered', null, 'Steering note delivered.'));
      return true;
    }
    const detail = (r && r.detail) || PDC.t('gui.composer.steer_failed', null, 'Steering note was not delivered.');
    S.ui.steerFailure = {
      text: text,
      detail: detail,
      jobEnded: !(S.status && S.status.job),
      epoch: RT.sessionEpoch,
    };
    PDC.toast(detail, true);
    return false;
  }, () => {
    const detail = PDC.t('errors.connection_failed', null, 'Could not reach the server.');
    S.ui.steerFailure = {
      text: text,
      detail: detail,
      jobEnded: !(S.status && S.status.job),
      epoch: RT.sessionEpoch,
    };
    PDC.toast(detail, true);
    return false;
  }).finally(() => {
    S.ui.steeringBusy = false;
    emit();
  });
}

function retrySteer() {
  const f = S.ui.steerFailure;
  const note = (f && f.text) || (S.drafts[S.mode] || '').trim();
  if (!note) { S.ui.steerFailure = null; emit(); return; }
  S.drafts[S.mode] = note;
  if (inputEl) inputEl.value = note;
  const j = S.status && S.status.job;
  if (j && j.kind === 'task' && S.status.allow_steering) {
    deliverSteer(note);
  } else {
    S.ui.steerFailure = null;
    emit();
    send();
  }
}

// ---- live stream drawer -----------------------------------------------------
function LiveStreamDrawer() {
  const j = job();
  const [open, setOpen] = useState(true);
  const [tab, setTab] = useState('reasoning');
  const paneRef = useRef(null);
  const scrollRafRef = useRef(0);
  const stickRef = useRef(true);
  const forceStopReady = useForceStopReady(j);
  const reasoning = (j && j.live_reasoning) || '';
  const content = (j && j.live_content) || '';
  const text = tab === 'reasoning' ? reasoning : content;
  useEffect(() => {
    stickRef.current = true;
  }, [j && j.id, tab]);
  useEffect(() => {
    if (!open || scrollRafRef.current || !stickRef.current) return;
    scrollRafRef.current = requestAnimationFrame(() => {
      scrollRafRef.current = 0;
      const el = paneRef.current;
      if (el && stickRef.current) el.scrollTop = el.scrollHeight;
    });
  }, [text, tab, open, j && j.id]);
  useEffect(() => () => {
    if (scrollRafRef.current) cancelAnimationFrame(scrollRafRef.current);
    scrollRafRef.current = 0;
  }, []);
  if (!j) return null;
  const phase = j.stream_phase || '';
  const stopped = !!j.cancelled;
  const nonLlmLabel = nonLlmPhaseLabel(j.kind);
  const isNonLlm = !!nonLlmLabel;
  const label = stopped
    ? PDC.t('gui.live.stopped', null, PDC.lang === 'es' ? 'Detenido por el usuario' : 'Stopped by user')
    : phase === 'reasoning' ? PDC.t('gui.live.thinking', null, PDC.lang === 'es' ? 'Pensando\u2026' : 'Thinking...')
    : phase === 'content' ? PDC.t('gui.live.writing', null, PDC.lang === 'es' ? 'Escribiendo c\u00f3digo\u2026' : 'Writing code...')
    : (nonLlmLabel || PDC.t('gui.live.waiting', null, PDC.lang === 'es' ? 'Esperando al modelo\u2026' : 'Waiting for the model...'));
  const tokens = Number(j.live_tokens || 0);
  const speed = Number(j.live_tok_per_sec || 0);
  const showStats = !isNonLlm || tokens > 0 || speed > 0;
  const stopLabel = stopButtonLabel(j, forceStopReady);
  const stopTitle = stopButtonTitle(j, forceStopReady);
  return html`
    <div class=${'live-drawer' + (open ? ' open' : '') + (stopped ? ' stopped' : '')}
         id="liveStreamDrawer">
      <div class="live-head">
        <button class="live-toggle" aria-expanded=${open} title=${open ? 'collapse live stream' : 'expand live stream'}
                onClick=${() => setOpen(!open)}>${open ? '\u25BE' : '\u25B8'}</button>
        <span class=${'live-phase ' + (stopped ? 'stopped' : (phase || (isNonLlm ? 'non-llm' : 'waiting')))}>
          <i class="live-dot"></i>${label}</span>
        ${showStats ? html`<span class="live-stat"><b>${PDC.fmtInt(tokens)}</b> tok</span>` : null}
        <span class="grow"></span>
        <button id="liveStopBtn" class=${'ghost small live-stop' + (forceStopReady ? ' danger' : '')}
                title=${stopTitle || null}
                disabled=${!!(stopped && !forceStopReady)}
                onClick=${() => stop(forceStopReady)}>${stopLabel}</button>
      </div>
      ${open ? html`
        <div class="live-tabs" role="tablist" onKeyDown=${(e) => handleTablistKeyDown(e)}>
          <button class=${'live-tab' + (tab === 'reasoning' ? ' on' : '')}
                  role="tab" aria-selected=${tab === 'reasoning' ? 'true' : 'false'}
                  tabIndex=${tab === 'reasoning' ? 0 : -1}
                  onClick=${() => setTab('reasoning')}>Reasoning ${'<think>'}</button>
          <button class=${'live-tab' + (tab === 'content' ? ' on' : '')}
                  role="tab" aria-selected=${tab === 'content' ? 'true' : 'false'}
                  tabIndex=${tab === 'content' ? 0 : -1}
                  onClick=${() => setTab('content')}>Live Output</button>
          <span class="muted small-text grow">${stopped ? label : (stickRef.current ? 'auto-scrolling' : 'paused')}</span>
        </div>
        <pre class=${'live-pane ' + (tab === 'reasoning' ? 'reason-text' : 'output-text')}
             aria-live="off"
             ref=${paneRef}
             onScroll=${(e) => {
               const el = e.currentTarget;
               stickRef.current = (el.scrollHeight - el.scrollTop - el.clientHeight) < 40;
             }}>${text || (isNonLlm
               ? (j.title || nonLlmLabel)
               : (tab === 'reasoning'
                 ? 'No reasoning yet. Models that expose hidden thinking stream it here.'
                 : 'Output starts as the model writes.'))}</pre>` : null}
    </div>`;
}

// ---- job / collapse / run helpers -------------------------------------------
function collapseDone() {
  S.msgs.forEach((m) => {
    if ((m.role === 'stream' || m.role === 'activity') && m.job && !jobActive(m.job)) m.uiOpen = false;
  });
  S.msgTick++;
}
function jobActive(id) { return !!(job() && job().id === id); }

function planIsComplete() {
  const p = S.plan || {};
  const tasks = p.tasks || [];
  return !!p.exists && tasks.length > 0 && tasks.every((t) => t.status !== 'todo');
}
function markPlanGenerating(payload) {
  if (!payload || payload.mode !== 'auto' || !planIsComplete()) return;
  S.ui.planGenerating = true;
  S.ui.planGenFrom = { path: S.plan.path || '', text: S.plan.text || '', mtime: S.plan.mtime || 0 };
  emit();
}
function startRun(payload, path) {
  markPlanGenerating(payload);
  RT._lastStartAt = Date.now();
  return PDC.api(path || '/api/run', payload).then((j) => {
    if (!j.ok) {
      PDC.toast(j.detail || 'could not start', true);
      if (!job()) { S.ui.planGenerating = false; S.ui.planGenFrom = null; }
    } else {
      RT._lastStartAt = Date.now();
    }
    refreshState();
    return j;
  }, (e) => {
    if (!job()) { S.ui.planGenerating = false; S.ui.planGenFrom = null; }
    throw e;
  });
}
function stop(force) {
  const j = S.status && S.status.job;
  if (force !== true && RT._lastStartAt && (Date.now() - RT._lastStartAt) < 400) {
    return Promise.resolve({ ok: false, ignored: 'debounce' });
  }
  const nowSec = Date.now() / 1000;
  const forceReady = isForceStopReady(j, nowSec);
  const shouldForce = force === true || (force !== false && forceReady);
  if (j && !j.cancelled) {
    j.cancelled = true;
    j.cancelled_at = nowSec;
    j._localCancelledAt = Date.now();
    emit();
  }
  const payload = shouldForce ? { force: true } : {};
  return PDC.api('/api/stop', payload).then((res) => {
    refreshState();
    return res;
  }, () => {
    refreshState();
    return { ok: false };
  });
}

// ---- snapshot + SSE stream --------------------------------------------------
function addMsg(m) {
  if (!m || m.id == null) return;
  const i = S.msgs.findIndex((x) => x.id === m.id);
  if (i >= 0) {
    const prev = S.msgs[i];
    const merged = { ...prev, ...m, rev: (prev.rev || 0) + 1 };
    if (m.role === 'stream' && prev.role !== 'stream') {
      merged.role = prev.role;
      merged.text = prev.text;
    }
    S.msgs = S.msgs.slice();
    S.msgs[i] = merged;
  } else {
    m.rev = 0;
    if (m.role === 'stream' || m.role === 'activity') m.uiOpen = jobActive(m.job);
    S.msgs = S.msgs.concat([m]);
  }
  S.msgTick++;
}

function reconcileMessages(incoming) {
  if (!Array.isArray(incoming)) return;
  if (!incoming.length) {
    if (S.msgs.length) { S.msgs = []; S.msgTick++; }
    return;
  }
  const old = new Map(S.msgs.map((m) => [m.id, m]));
  const seen = new Set();
  let changed = incoming.length !== S.msgs.length;
  const merged = incoming.map((m) => {
    seen.add(m.id);
    const prev = old.get(m.id);
    if (!prev) { changed = true; return { ...m, rev: 0 }; }
    const staleStream = m.role === 'stream' && prev.role !== 'stream';
    let text = staleStream ? (prev.text || '')
      : (typeof m.text === 'string' ? m.text : (prev.text || ''));
    if (m.role === 'stream' && prev.role === 'stream'
        && (prev.text || '').length > text.length) text = prev.text;
    const role = staleStream ? prev.role : (m.role || prev.role);
    const dirty = text !== prev.text || role !== prev.role
      || Object.keys(m).some((k) => k !== 'text' && k !== 'role'
        && k !== 'rev' && k !== 'uiOpen'
        && JSON.stringify(m[k]) !== JSON.stringify(prev[k]));
    if (dirty) changed = true;
    return { ...prev, ...m, text, role, rev: (prev.rev || 0) + (dirty ? 1 : 0) };
  });
  const newest = incoming.length ? incoming[incoming.length - 1].id : 0;
  S.msgs.forEach((m) => {
    if (!seen.has(m.id) && m.id > newest) { merged.push(m); changed = true; }
  });
  if (!changed) return;
  merged.sort((a, b) => a.id - b.id);
  S.msgs = merged;
  S.msgTick++;
}

const TAB_SCOPED_GET_PREFIXES = [
  '/api/review', '/api/plan', '/api/prompt/report',
  '/api/runner/targets', '/api/checkpoints',
  '/api/files', '/api/backups', '/api/preview',
];
function isTabScopedGet(path, body, method) {
  const m = String(method || (body === undefined ? 'GET' : 'POST')).toUpperCase();
  if (m !== 'GET') return false;
  const p = String(path || '');
  return TAB_SCOPED_GET_PREFIXES.some((prefix) => (
    p === prefix || p.startsWith(prefix + '?') || p.startsWith(prefix + '/')
  ));
}
function installTabEpochApiGuard() {
  if (typeof PDC === 'undefined' || typeof PDC.api !== 'function' || PDC.api._epochStamped) return;
  const rawApi = PDC.api;
  const wrapped = function epochStampedApi(path, body, method) {
    if (!isTabScopedGet(path, body, method)) return rawApi(path, body, method);
    const epoch = RT.sessionEpoch;
    const sid = S.activeSessionId || RT.GUI_DEFAULT_SESSION;
    const stale = () => (epoch !== RT.sessionEpoch || sid !== (S.activeSessionId || RT.GUI_DEFAULT_SESSION));
    return rawApi(path, body, method).then(
      (res) => (stale() ? new Promise(() => {}) : res),
      (err) => (stale() ? new Promise(() => {}) : Promise.reject(err))
    );
  };
  wrapped._epochStamped = true;
  PDC.api = wrapped;
}

const MAX_BACKOFF_MS = 30000;
let snapshotRetryAttempt = 0;
let snapshotRetryTimer = 0;
let sseReconnectAttempt = 0;
let sseReconnectTimer = 0;
let sseHealthInstalled = false;

function backoffDelayMs(attempt) {
  return Math.min(MAX_BACKOFF_MS, 500 * Math.pow(2, Math.min(6, attempt)));
}

function scheduleSnapshotRetry(epoch, sid) {
  if (snapshotRetryTimer) clearTimeout(snapshotRetryTimer);
  const delay = backoffDelayMs(snapshotRetryAttempt++);
  snapshotRetryTimer = setTimeout(() => {
    snapshotRetryTimer = 0;
    if (epoch !== RT.sessionEpoch || sid !== S.activeSessionId) return;
    loadSnapshot();
  }, delay);
}

function scheduleSseReconnect(epoch, sid) {
  if (sseReconnectTimer) return;
  const delay = backoffDelayMs(sseReconnectAttempt++);
  sseReconnectTimer = setTimeout(() => {
    sseReconnectTimer = 0;
    if (epoch !== RT.sessionEpoch || sid !== S.activeSessionId) return;
    loadSnapshot();
  }, delay);
}

function ensureSseHealthCheck(forceOnLost) {
  if (typeof document !== 'undefined' && document.hidden) return;
  const es = RT.es;
  if (!es || es.readyState === 2 || forceOnLost || (S.connLost && es.readyState !== 1)) {
    if (es) { try { es.close(); } catch (e) {} RT.es = null; }
    sseReconnectAttempt = 0;
    snapshotRetryAttempt = 0;
    if (sseReconnectTimer) { clearTimeout(sseReconnectTimer); sseReconnectTimer = 0; }
    if (snapshotRetryTimer) { clearTimeout(snapshotRetryTimer); snapshotRetryTimer = 0; }
    loadSnapshot();
  } else if (es.readyState === 1) {
    refreshState();
  }
}

function _closeAllSseStreams() {
  if (RT.es) {
    try { RT.es.onopen = null; RT.es.onerror = null; RT.es.close(); } catch (e) {}
    RT.es = null;
  }
  if (RT._openStreams && RT._openStreams.size) {
    RT._openStreams.forEach((s) => {
      try { s.onopen = null; s.onerror = null; s.close(); } catch (e) {}
    });
    RT._openStreams.clear();
  }
}

function installSseHealthListeners() {
  if (sseHealthInstalled || typeof document === 'undefined' || typeof window === 'undefined') return;
  sseHealthInstalled = true;
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) ensureSseHealthCheck(false);
  });
  window.addEventListener('online', () => {
    sseReconnectAttempt = 0;
    snapshotRetryAttempt = 0;
    ensureSseHealthCheck(true);
  });
  window.addEventListener('pageshow', () => {
    ensureSseHealthCheck(false);
  });
  window.addEventListener('pagehide', _closeAllSseStreams);
  window.addEventListener('beforeunload', _closeAllSseStreams);
}

function refreshLiveAgents() {
  const epoch = RT.sessionEpoch;
  const sid = S.activeSessionId;
  return PDC.api('/api/agents').then((j) => {
    if (epoch !== RT.sessionEpoch || sid !== S.activeSessionId) return;
    if (j && j.ok && Array.isArray(j.agents)) {
      S.liveAgents = j.agents.filter((a) => ['running', 'waiting_permission'].indexOf(a.state) >= 0);
      emit();
    }
  }, () => {});
}

// Incremented on every rate-limit SSE transition. A `/api/state` snapshot
// requested before such an event may still carry the old rate_limit value
// (usually null right before the 429 pause); never let that stale response
// overwrite the newer event state.
let rateLimitEventEpoch = 0;

function hydrateRateLimit(rl) {
  if (!rl) { S.rateLimit = null; return; }
  const resetAt = Number(rl.reset_at)
    || (Date.now() / 1000 + Number(rl.retry_after_s || 0));
  S.rateLimit = {
    provider: String(rl.provider || ''),
    reset_at: resetAt,
    retry_after_s: Number(rl.retry_after_s) || 0,
    auto_resume: !!rl.auto_resume,
    jobId: Number(rl.job_id) || (S.status && S.status.job ? S.status.job.id : 0),
    credential_id: String(rl.credential_id || ''),
    hard_quota: !!rl.hard_quota,
  };
}

function loadSnapshot() {
  installTabEpochApiGuard();
  installSseHealthListeners();
  if (snapshotRetryTimer) { clearTimeout(snapshotRetryTimer); snapshotRetryTimer = 0; }
  if (sseReconnectTimer) { clearTimeout(sseReconnectTimer); sseReconnectTimer = 0; }
  const epoch = RT.sessionEpoch;
  const sid = S.activeSessionId;
  return PDC.api('/api/snapshot').then((snap) => {
    if (epoch !== RT.sessionEpoch || sid !== S.activeSessionId) return;
    if (snap && snap._status === 404 && S.activeSessionId !== RT.GUI_DEFAULT_SESSION) {
      PDC.toast('That tab was closed.', true);
      switchGuiSession(RT.GUI_DEFAULT_SESSION, { keep: false });
      return;
    }
    if (!snap || snap._status !== 200) {
      if (!S.connLost) { S.connLost = true; emit(); }
      scheduleSnapshotRetry(epoch, sid);
      return;
    }
    snapshotRetryAttempt = 0;
    S.msgs = (snap.messages || []).map((m) => ({ ...m, rev: 0 }));
    S.msgTick++;
    const status = snap.status || {};
    RT.lastJobId = status.job ? status.job.id : 0;
    RT.lastReviewKey = status.review ? status.review.id + ':' + status.review.outcome : '';
    RT.lastFilesSig = status.files_sig || '';
    applyStatus(status);
    hydrateRateLimit(status.rate_limit || null);
    if (RT.term) RT.term.reset(snap.term || '');
    else RT.pendingTermText = snap.term || '';
    connect(snap.seq || 0);
    loadReview();
    loadPlan();
    if (S.status.root && S.ws.tab === 'files') loadFiles(true);
    loadPreview();
    refreshLiveAgents();
    emit();
  }, () => {
    if (epoch !== RT.sessionEpoch || sid !== S.activeSessionId) return;
    if (!S.connLost) { S.connLost = true; emit(); }
    scheduleSnapshotRetry(epoch, sid);
  });
}

function connect(seq) {
  installTabEpochApiGuard();
  installSseHealthListeners();
  // Pop-out windows poll on demand instead of holding a persistent EventSource.
  // Chromium allows only 6 HTTP/1.1 connections per origin; six popouts each
  // holding an SSE stream starved the main GUI's fetch/Exit requests.
  if (S.ui && S.ui.popout) {
    if (RT.es) { try { RT.es.close(); } catch (e) {} RT.es = null; }
    return;
  }
  if (sseReconnectTimer) { clearTimeout(sseReconnectTimer); sseReconnectTimer = 0; }
  const epoch = RT.sessionEpoch;
  const sid = S.activeSessionId;
  const url = eventsUrl(seq);
  if (RT.es && RT.es.readyState !== 2 && RT.es._pdcUrl === url) {
    if (RT.es.readyState === 1 && S.connLost) { S.connLost = false; emit(); }
    return;
  }
  _closeAllSseStreams();
  if (!RT._openStreams) RT._openStreams = new Set();
  const stream = new EventSource(url);
  stream._pdcUrl = url;
  RT._openStreams.add(stream);
  RT.es = stream;
  const on = (type, fn) => stream.addEventListener(type, (e) => {
    if (RT.es !== stream || epoch !== RT.sessionEpoch || sid !== S.activeSessionId) return;
    fn(JSON.parse(e.data));
  });
  on('msg_new', (e) => { addMsg(e.msg); emit(); });
  on('msg_append', (e) => {
    const m = S.msgs.find((x) => x.id === e.id);
    if (!m) { refreshState({ full: true }); return; }
    m.text += e.text; m.rev = (m.rev || 0) + 1; S.msgTick++;
    emit();
  });
  on('msg_set', (e) => {
    const i = S.msgs.findIndex((x) => x.id === e.id);
    if (i < 0) { refreshState({ full: true }); return; }
    const prev = S.msgs[i];
    const fields = { ...e.fields };
    if (prev.role === 'assistant' && fields.role === 'stream') delete fields.role;
    S.msgs = S.msgs.slice();
    S.msgs[i] = { ...prev, ...fields, rev: (prev.rev || 0) + 1 };
    S.msgTick++; emit();
  });
  on('msgs_clear', () => { S.msgs = []; S.msgTick++; S.loop = null; emit(); });
  on('term', (e) => RT.termFeed(e.text));
  on('term_clear', () => { if (RT.term) RT.term.reset(''); });
  const onLiveTelemetry = (e) => {
    const cand = e && (typeof e.live_telemetry === 'object' ? e.live_telemetry
      : (e.tokens != null || e.cost_usd != null ? e : null));
    if (cand && typeof cand === 'object') {
      S.liveTelemetry = cand;
      emit();
    }
  };
  on('live_telemetry', onLiveTelemetry);
  on('usage', (e) => {
    onLiveTelemetry(e);
    refreshState();
  });
  if (RT.bindCoreSseHandlers) RT.bindCoreSseHandlers(on);
  on('stream', (e) => {
    const j = S.status.job;
    if (!j || (e && e.job != null && e.job !== j.id)) return;
    if (e.delta_reasoning) {
      j.live_reasoning = ((j.live_reasoning || '') + e.delta_reasoning).slice(-MAX_LIVE_DISPLAY);
      j.reasoning_text = ((j.reasoning_text || '') + e.delta_reasoning).slice(-MAX_LIVE_DISPLAY);
    }
    if (e.delta_content) j.live_content = ((j.live_content || '') + e.delta_content).slice(-MAX_LIVE_DISPLAY);
    if (e.phase) j.stream_phase = e.phase;
    if (e.tokens != null) j.live_tokens = e.tokens;
    if (e.tok_per_sec != null) j.live_tok_per_sec = e.tok_per_sec;
    if (e.reasoning_ms != null) j.reasoning_ms = e.reasoning_ms;
    j.live_updated = e.updated || Date.now() / 1000;
    emit();
  });
  on('tool_timeline', (e) => {
    const j = S.status.job;
    if (!j || !e || !e.item || (e.job != null && e.job !== j.id)) return;
    const tl = Array.isArray(j.tool_timeline) ? j.tool_timeline.slice() : [];
    const idx = tl.findIndex((x) => x.id === e.item.id);
    if (idx >= 0) tl[idx] = e.item;
    else tl.push(e.item);
    j.tool_timeline = tl.slice(-80);
    emit();
  });
  on('subagent', (e) => {
    const j = S.status.job;
    if (!j || !e || !Array.isArray(e.subagents) || (e.job != null && e.job !== j.id)) return;
    j.subagents = e.subagents.slice(-32);
    emit();
  });
  on('security', (e) => {
    if (e && e.message) PDC.toast(e.message);
    refreshState();
  });
  on('notify', (e) => {
    if (!e || !e.title) return;
    const term = String(e.terminal_status || e.event || '').toLowerCase();
    const isErr = term === 'failed' || term === 'error' || term === 'budget';
    const isNonSuccess = isErr || term === 'cancelled' || term === 'canceled'
      || term === 'stopped' || term === 'partial' || term === 'blocked';
    const title = (e.terminal_status && isNonSuccess)
      ? (isErr ? PDC.t('gui.alerts.job_failed', null, 'Pedacito: Run failed')
        : term === 'partial' ? PDC.t('gui.alerts.job_partial', null, PDC.lang === 'es' ? 'Pedacito: Ejecuci\u00f3n parcial' : 'Pedacito: Run partial')
        : term === 'blocked' ? PDC.t('gui.alerts.job_blocked', null, PDC.lang === 'es' ? 'Pedacito: Ejecuci\u00f3n bloqueada' : 'Pedacito: Run blocked')
        : PDC.t('gui.alerts.job_cancelled', null, PDC.lang === 'es' ? 'Pedacito: Ejecuci\u00f3n detenida' : 'Pedacito: Run stopped'))
      : e.title;
    PDC.toast(e.body ? title + ' \u2014 ' + e.body : title, isNonSuccess);
    if (document.hidden) {
      setTitleAttention(isNonSuccess || e.event === 'permission' ? '\u26A0' : '\u25CF');
      fireWebNotification(title, '');
    }
  });
  on('interleaved', (e) => {
    const eng = S.status && S.status.engine;
    if (eng && e && e.kind) {
      eng.interleaved = (eng.interleaved || []).concat([e]).slice(-120);
      emit();
    }
  });
  on('update', () => refreshState());
  on('update_run', (e) => {
    if (e && e.running) S.ui.updateRunHidden = false;
    refreshState();
  });
  on('update_output', (e) => {
    const r = S.status.update_run;
    if (r && e && typeof e.line === 'string') {
      r.output = ((r.output || '') + e.line + '\n').slice(-100000);
      emit();
    }
  });
  on('permission', () => refreshState());
  on('permission_decided', () => refreshState());
  on('queue_updated', () => refreshState());
  on('plan', () => loadPlan());
  ['step', 'call', 'fold', 'verify', 'gate_error', 'rate_limit', 'rate_limit_pause', 'finish'].forEach((t) => on(t, (e) => {
    if (PDC.traceEvent) PDC.traceEvent(t, e);
  }));
  // WP-9801: the run's execution-loop decision (Part A `loop_selected` event).
  // Keep the run-header pill's exact rationale fresh and extend the open
  // Execution Trace Inspector in place.
  on('loop_selected', (e) => {
    if (e && (e.mode || e.selected_loop)) S.loop = e;
    if (PDC.traceEvent) PDC.traceEvent('loop_selected', e);
    emit();
  });
  on('rate_limit', (e) => {
    rateLimitEventEpoch++;
    hydrateRateLimit(e);
    emit();
  });
  on('rate_limit_pause', (e) => {
    rateLimitEventEpoch++;
    hydrateRateLimit(e);
    emit();
  });
  on('rate_limit_resume', () => {
    rateLimitEventEpoch++;
    S.rateLimit = null;
    emit();
  });
  on('status', () => {
    const epoch = rateLimitEventEpoch;
    const p = refreshState();
    if (p && p.then) p.then(() => {
      if (epoch !== rateLimitEventEpoch) return;
      if (S.status) hydrateRateLimit(S.status.rate_limit || null);
    });
  });
  ['review', 'review_done'].forEach((t) => on(t, () => refreshState()));
  stream.addEventListener('resync', () => {
    if (RT.es !== stream || epoch !== RT.sessionEpoch || sid !== S.activeSessionId) return;
    if (RT._openStreams) RT._openStreams.delete(stream);
    stream.close();
    if (RT.es === stream) RT.es = null;
    snapshotRetryAttempt = 0;
    loadSnapshot();
  });
  stream.onopen = () => {
    if (RT.es !== stream || epoch !== RT.sessionEpoch || sid !== S.activeSessionId) return;
    sseReconnectAttempt = 0;
    if (sseReconnectTimer) { clearTimeout(sseReconnectTimer); sseReconnectTimer = 0; }
    const wasLost = !!S.connLost;
    if (wasLost) {
      S.connLost = false;
      emit();
      // loadSnapshot already refreshed the initial state before connect(seq);
      // only a recovered stream needs a fresh full poll to catch missed events.
      refreshState({ full: true });
    }
  };
  stream.onerror = () => {
    if (RT.es !== stream || epoch !== RT.sessionEpoch || sid !== S.activeSessionId) return;
    if (!S.connLost) { S.connLost = true; emit(); }
    if (stream.readyState === 2) {
      if (RT._openStreams) RT._openStreams.delete(stream);
      try { stream.close(); } catch (e) {}
      if (RT.es === stream) RT.es = null;
      scheduleSseReconnect(epoch, sid);
    }
  };
}

// ---- project, threads, how & mode-check actions -----------------------------
function openProject(path, profile) {
  if (!path) { PDC.toast('Enter a project folder (or use Browse).', true); return; }
  PDC.api('/api/project', { path, profile: profile || '' }).then((j) => {
    if (!j.ok) PDC.toast(j.detail || 'busy', true);
    refreshState();
  });
}

let peekTimer = 0;
function peek(path) {
  clearTimeout(peekTimer);
  peekTimer = setTimeout(() => {
    if (!path || path === RT.peeked || path === S.status.root) return;
    PDC.api('/api/peek', { path }).then((j) => {
      if (!j.ok) return;
      RT.peeked = path;
      S.peek = j;
      emit();
    });
  }, 450);
}

function startNewProject() {
  const text = inputEl ? inputEl.value : (S.drafts[S.mode] || '');
  S.drafts.new = text;
  writeDraft(text);
  S.mode = 'new';
  if (!opt('new', 'project')) {
    const s = S.status;
    S.opts.new.project = s.suggested_new_project || '';
  }
  try { localStorage.setItem('pedacito_mode', 'new'); } catch (e) {}
  S.ui.optsOpen = false;
  emit();
  setTimeout(() => { const el = $('input'); if (el) el.focus(); }, 30);
}

function switchSessionProfile(name) {
  const sid = S.activeSessionId;
  PDC.api('/api/sessions/' + encodeURIComponent(sid) + '/profile',
          { profile: name || '' }).then((j) => {
    if (!j.ok) PDC.toast(j.detail || 'Could not switch this tab\u2019s profile.', true);
    refreshState();
  });
}

function buildIndex(summarise) {
  PDC.api('/api/index', { summarise }).then((j) => {
    if (!j.ok) PDC.toast(j.detail || 'busy', true);
    else if (j.detail) PDC.toast(j.detail);
    refreshState();
  }).catch(() => PDC.toast('Could not reach the GUI server to build the index.', true));
}

function setAutoRoute(on) {
  PDC.api('/api/settings/set', { file: 'user', changes: { auto_route_specialties: !!on } })
    .then((j) => {
      if (!j.ok) { PDC.toast(j.detail || 'could not change Auto-delegate (specialist delegation)', true); return; }
      PDC.toast(on ? 'Auto-delegate on: specialist delegation sends each task to the profile whose specialty fits.'
                   : 'Auto-delegate off: specialist delegation is off; every task stays on the active profile.');
      refreshState();
    });
}

function setAllowSubagents(on) {
  PDC.api('/api/settings/set', { file: 'user', changes: { allow_subagents: !!on } })
    .then((j) => {
      if (!j.ok) { PDC.toast(j.detail || 'could not change Subagents (allow_subagents)', true); return; }
      if (S.status) S.status.allow_subagents = !!on;
      emit();
      PDC.toast(on ? 'Subagents on: isolated worker subagents are enabled (allow_subagents = true).'
                   : 'Subagents off: isolated worker subagents are disabled (allow_subagents = false).');
      refreshState();
    });
}

function setPostEditVerify(on) {
  const s = S.status || {};
  let cmd = String(s.auto_verify || '').trim();
  if (on && !cmd) cmd = String(s.detected_test_command || '').trim();
  if (on && !cmd) {
    emit();
    PDC.toast('No test command detected, so auto_verify stays empty. Set test_command or auto_verify in config.toml; the syntax, static and contract gates and scoped impacted tests still run.', true);
    return;
  }
  PDC.api('/api/settings/set', { file: 'user', changes: { auto_verify: on ? cmd : '' } })
    .then((j) => {
      if (!j.ok) { PDC.toast(j.detail || 'could not change post-edit verification', true); return; }
      S.status.auto_verify = on ? cmd : '';
      emit();
      if (!on) PDC.toast('Post-edit verify off: auto_verify cleared. The syntax, static and contract gates still run on every edit.');
      else PDC.toast('Post-edit verify on: ' + cmd + ' runs after each Auto task; failures feed the repair rounds.');
      refreshState();
    });
}

// WP-9901B Slice 4B: opt-in read-only Critic Pass. Same /api/settings/set
// contract as the other capability toggles; critic_pass is a backend field
// (Slice 4A), so a missing key errors honestly instead of being dropped.
function setCriticPass(on) {
  PDC.api('/api/settings/set', { file: 'user', changes: { critic_pass: !!on } })
    .then((j) => {
      if (!j.ok) { PDC.toast(j.detail || 'could not change Critic Pass (critic_pass)', true); return; }
      if (S.status) S.status.critic_pass = !!on;
      emit();
      PDC.toast(on
        ? PDC.t('gui.power.critic_on_toast', null, 'Critic Pass on: a read-only adversarial critic reviews the finished work before it is declared done.')
        : PDC.t('gui.power.critic_off_toast', null, 'Critic Pass off: runs finish without the extra reviewer pass.'));
      refreshState();
    });
}

function setCriticProfile(name) {
  const value = String(name || '').trim();
  PDC.api('/api/settings/set', { file: 'user', changes: { critic_profile: value } })
    .then((j) => {
      if (!j.ok) { PDC.toast(j.detail || 'could not change the critic reviewer profile (critic_profile)', true); return; }
      if (S.status) S.status.critic_profile = value;
      emit();
      PDC.toast(value
        ? PDC.t('gui.power.critic_profile_toast', { profile: value },
          'Critic reviewer profile: ' + value + '.')
        : PDC.t('gui.power.critic_profile_cleared_toast', null,
          'Critic reviewer profile cleared \u2014 the critic runs on the active profile.'));
      refreshState();
    });
}

function setReasoningEffort(level) {
  PDC.api('/api/effort', { level }).then((j) => {
    if (!j.ok) { PDC.toast(j.detail || 'could not set reasoning effort', true); return; }
    S.status.reasoning_effort = j.reasoning_effort || level;
    emit();
    PDC.toast(level === 'default'
      ? 'Reasoning effort: default (no reasoning_effort field is sent)'
      : 'Reasoning effort: ' + level + ' (sent as reasoning_effort to local-moe and reasoning APIs)');
  });
}

function swapTranscript(clearMsgs) {
  if (clearMsgs) { S.msgs = []; S.msgTick++; emit(); }
  refreshState();
}
function newThread() {
  const token = RT.beginThreadSwitch ? RT.beginThreadSwitch('new') : null;
  const req = PDC.api('/api/threads/new', { profile: S.status.profile || '' }).then((j) => {
    if (!j || !j.ok) {
      if (RT.cancelThreadSwitch) RT.cancelThreadSwitch(token);
      PDC.toast((j && j.detail) || 'could not start a new chat', true);
      return;
    }
    if (RT.finishThreadSwitch) RT.finishThreadSwitch(j.id, token);
    swapTranscript(!RT.finishThreadSwitch);
  }, () => {
    if (RT.cancelThreadSwitch) RT.cancelThreadSwitch(token);
    PDC.toast('could not start a new chat', true);
  }).finally(() => {
    if (RT.pendingNewThreadPromise === req) RT.pendingNewThreadPromise = null;
  });
  RT.pendingNewThreadPromise = req;
  return req;
}
function selectThread(id) {
  if (!id || id === S.status.active_thread_id) return;
  const token = RT.beginThreadSwitch ? RT.beginThreadSwitch('select') : null;
  const req = PDC.api('/api/threads/select', { id }).then((j) => {
    if (!j || !j.ok) {
      if (RT.cancelThreadSwitch) RT.cancelThreadSwitch(token);
      PDC.toast((j && j.detail) || 'could not open that chat', true);
      return;
    }
    if (RT.finishThreadSwitch) RT.finishThreadSwitch(j.id || id, token);
    swapTranscript(!RT.finishThreadSwitch);
  }, () => {
    if (RT.cancelThreadSwitch) RT.cancelThreadSwitch(token);
    PDC.toast('could not open that chat', true);
  }).finally(() => {
    if (RT.pendingNewThreadPromise === req) RT.pendingNewThreadPromise = null;
  });
  RT.pendingNewThreadPromise = req;
  return req;
}

function askHow(query) {
  query = (query || '').trim();
  if (!query) return;
  S.how.query = query;
  S.how.loading = true;
  S.how.error = '';
  S.how.answer = null;
  emit();
  PDC.api('/api/how', { query, use_model: !!S.how.useModel }).then((j) => {
    S.how.loading = false;
    if (j._status !== 200 || !j.ok) S.how.error = j.detail || 'Could not build a help answer.';
    else S.how.answer = j;
    emit();
  }, () => {
    S.how.loading = false;
    S.how.error = 'The GUI server did not answer.';
    emit();
  });
}
function helpOpen() { S.howDrawer.open = true; emit(); }
function helpClose() { S.howDrawer.open = false; emit(); }
function helpToggle() { if (S.howDrawer.open) helpClose(); else helpOpen(); }

let modeCheckTimer = 0;
function scheduleModeCheck(text) {
  clearTimeout(modeCheckTimer);
  const trimmed = (text || '').trim();
  if (S.ui.modeConfirm && S.ui.modeConfirm.text !== trimmed) {
    S.ui.modeConfirm = null;
    emit();
  }
  if (S.mode !== 'auto' || !trimmed) {
    if (S.ui.modeCheck) { S.ui.modeCheck = null; emit(); }
    return;
  }
  modeCheckTimer = setTimeout(() => {
    PDC.api('/api/mode-check', { text: trimmed, mode: 'auto' }).then((j) => {
      if (S.mode !== 'auto' || (S.drafts.auto || '').trim() !== trimmed) return;
      S.ui.modeCheck = { text: trimmed, mismatch: !!j.mismatch, reason: j.reason || '' };
      if (!j.mismatch) S.ui.autoAck = null;
      emit();
    }, () => {});
  }, 350);
}
function carryDraftToTask() {
  const text = S.drafts.auto || '';
  S.drafts.task = text;
  S.drafts.auto = '';
  S.ui.modeCheck = null; S.ui.modeConfirm = null; S.ui.autoAck = null;
  S.mode = 'task';
  try { localStorage.setItem('pedacito_mode', 'task'); } catch (e) {}
  writeDraft(text);
  if (inputEl) inputEl.value = text;
  emit();
}
function switchToTaskMode() { carryDraftToTask(); }
function runAsTaskFromConfirm() {
  const text = S.ui.modeConfirm ? S.ui.modeConfirm.text : (S.drafts.auto || '');
  S.drafts.auto = text;
  carryDraftToTask();
  send();
}
function runAutoAnyway() {
  S.ui.autoAck = S.ui.modeConfirm ? S.ui.modeConfirm.text : (S.drafts.auto || '').trim();
  S.ui.modeConfirm = null;
  emit();
  send(true);
}

// ---- workspace panel loaders & virtualization helpers ----------------------
function computeVirtualWindow(opts) {
  const o = opts || {};
  const totalCount = Math.max(0, Math.floor(Number(o.totalCount) || 0));
  const rowHeight = Math.max(1, Number(o.rowHeight) || 24);
  const viewportHeight = Math.max(rowHeight, Number(o.viewportHeight) || 360);
  const overscan = Math.max(0, Math.floor(o.overscan == null ? 12 : Number(o.overscan)));
  const totalHeight = totalCount * rowHeight;
  const maxScroll = Math.max(0, totalHeight - viewportHeight);
  const scrollTop = Math.max(0, Math.min(maxScroll, Number(o.scrollTop) || 0));
  const visibleCount = Math.max(1, Math.ceil(viewportHeight / rowHeight));
  const firstVisible = Math.floor(scrollTop / rowHeight);
  const start = totalCount ? Math.max(0, Math.min(totalCount - 1, firstVisible - overscan)) : 0;
  const end = totalCount ? Math.min(totalCount, firstVisible + visibleCount + overscan) : 0;
  return {
    start,
    end,
    topPad: start * rowHeight,
    bottomPad: Math.max(0, (totalCount - end) * rowHeight),
    totalHeight,
    visibleCount,
    scrollTop,
    rowHeight,
  };
}

function captureScrollAnchor(rows, scrollTop, rowHeight, getId) {
  if (!Array.isArray(rows) || !rows.length) {
    return { id: '', offset: 0, index: 0 };
  }
  const rh = Math.max(1, Number(rowHeight) || 24);
  const st = Math.max(0, Number(scrollTop) || 0);
  const idx = Math.max(0, Math.min(rows.length - 1, Math.floor(st / rh)));
  const idFn = typeof getId === 'function' ? getId : (r) => (r && r.id) || '';
  return {
    id: idFn(rows[idx]) || '',
    offset: Math.max(0, st - idx * rh),
    index: idx,
  };
}

function resolveAnchoredScrollTop(rows, anchor, prevScrollTop, rowHeight, viewportHeight, getId, fallbackId) {
  if (!Array.isArray(rows) || !rows.length) return 0;
  const rh = Math.max(1, Number(rowHeight) || 24);
  const vh = Math.max(rh, Number(viewportHeight) || 360);
  const maxScroll = Math.max(0, rows.length * rh - vh);
  const idFn = typeof getId === 'function' ? getId : (r) => (r && r.id) || '';
  if (anchor && anchor.id) {
    const idx = rows.findIndex((r) => idFn(r) === anchor.id);
    if (idx >= 0) {
      const off = Math.max(0, Number(anchor.offset) || 0);
      return Math.max(0, Math.min(maxScroll, idx * rh + off));
    }
  }
  if (fallbackId) {
    const fbIdx = rows.findIndex((r) => idFn(r) === fallbackId);
    if (fbIdx >= 0) {
      const prev = Math.max(0, Math.min(maxScroll, Number(prevScrollTop) || 0));
      const rowTop = fbIdx * rh;
      if (rowTop >= prev && rowTop + rh <= prev + vh) return prev;
      return Math.max(0, Math.min(maxScroll, rowTop));
    }
  }
  return Math.max(0, Math.min(maxScroll, Number(prevScrollTop) || 0));
}

function ensureIndexVisible(index, scrollTop, viewportHeight, rowHeight) {
  const rh = Math.max(1, Number(rowHeight) || 24);
  const vh = Math.max(rh, Number(viewportHeight) || 360);
  const idx = Math.max(0, Math.floor(Number(index) || 0));
  const st = Math.max(0, Number(scrollTop) || 0);
  const rowTop = idx * rh;
  const rowBottom = rowTop + rh;
  if (rowTop < st) return rowTop;
  if (rowBottom > st + vh) return Math.max(0, rowBottom - vh);
  return st;
}

function remapTreePath(path, oldPath, newPath) {
  const p = String(path || '');
  const o = String(oldPath || '').replace(/^\/+|\/+$/g, '');
  const n = String(newPath || '').replace(/^\/+|\/+$/g, '');
  if (!p || !o || !n) return p;
  if (p === o) return n;
  if (p.startsWith(o + '/')) return n + p.slice(o.length);
  return p;
}

function _remapTreeNodeId(nodeId, oldPath, newPath) {
  const id = String(nodeId || '');
  if (id.startsWith('f:')) return 'f:' + remapTreePath(id.slice(2), oldPath, newPath);
  if (id.startsWith('d:')) return 'd:' + remapTreePath(id.slice(2), oldPath, newPath);
  return id;
}

function reconcileTreeRename(state, oldPath, newPath) {
  const st = state || {};
  const o = String(oldPath || '').replace(/^\/+|\/+$/g, '');
  const n = String(newPath || '').replace(/^\/+|\/+$/g, '');
  const nextExpanded = new Set();
  const prevExpanded = st.expandedDirs instanceof Set ? st.expandedDirs : new Set();
  prevExpanded.forEach((dir) => nextExpanded.add(remapTreePath(dir, o, n)));
  if (n && n.indexOf('/') >= 0) {
    const parts = n.split('/');
    for (let i = 1; i < parts.length; i += 1) {
      nextExpanded.add(parts.slice(0, i).join('/'));
    }
  }
  const prevAnchor = st.scrollAnchor && typeof st.scrollAnchor === 'object' ? st.scrollAnchor : null;
  const nextAnchor = prevAnchor
    ? { ...prevAnchor, id: _remapTreeNodeId(prevAnchor.id, o, n) }
    : null;
  const nextFiles = Array.isArray(st.files)
    ? st.files.map((rel) => remapTreePath(rel, o, n))
    : st.files;
  return {
    ...st,
    files: nextFiles,
    selectedId: _remapTreeNodeId(st.selectedId || '', o, n),
    scrollAnchor: nextAnchor,
    expandedDirs: nextExpanded,
  };
}

function stepLinearSelection(rows, currentId, key, getId) {
  if (!Array.isArray(rows) || !rows.length) return null;
  const idFn = typeof getId === 'function' ? getId : (r) => (r && r.id) || '';
  const curIdx = currentId ? rows.findIndex((r) => idFn(r) === currentId) : -1;
  let nextIdx = curIdx >= 0 ? curIdx : 0;
  if (key === 'Home') nextIdx = 0;
  else if (key === 'End') nextIdx = rows.length - 1;
  else if (key === 'ArrowDown') nextIdx = curIdx < 0 ? 0 : Math.min(rows.length - 1, curIdx + 1);
  else if (key === 'ArrowUp') nextIdx = curIdx < 0 ? rows.length - 1 : Math.max(0, curIdx - 1);
  else return null;
  return { index: nextIdx, id: idFn(rows[nextIdx]) || '' };
}

function renameWorkspaceFile(oldRel, newRel) {
  if (!S || !S.ws) return;
  const o = String(oldRel || '').replace(/^\/+|\/+$/g, '');
  const n = String(newRel || '').replace(/^\/+|\/+$/g, '');
  if (!o || !n || o === n) return;
  const next = reconcileTreeRename(S.ws, o, n);
  S.ws.files = next.files || [];
  if (Array.isArray(S.ws.indexed)) {
    S.ws.indexed = S.ws.indexed.map((rel) => remapTreePath(rel, o, n));
    S.ws.indexedSet = new Set(S.ws.indexed);
  }
  S.ws.selectedId = next.selectedId;
  S.ws.scrollAnchor = next.scrollAnchor;
  S.ws.expandedDirs = next.expandedDirs;
  emit();
}

function loadFiles(force) {
  const epoch = RT.sessionEpoch;
  const sid = S.activeSessionId;
  const curRoot = (S.status && S.status.root) || '';
  if (S.ws._lastRoot !== curRoot) {
    S.ws._lastRoot = curRoot;
    S.ws.selectedId = '';
    S.ws.expandedDirs = new Set();
    S.ws.scrollTop = 0;
    S.ws.scrollAnchor = null;
  }
  if (!curRoot) {
    S.ws.files = [];
    S.ws.indexed = [];
    S.ws.monorepo = { tools: [], packages: [], workspaces: [] };
    S.ws.packages = [];
    return Promise.resolve();
  }
  if (!force && S.ws.sig === (S.status.files_sig || '')) { emit(); return Promise.resolve(); }
  S.ws.loading = true; emit();
  return PDC.api(force ? '/api/files?refresh=1' : '/api/files').then((j) => {
    if (epoch !== RT.sessionEpoch || sid !== S.activeSessionId) return;
    S.ws.loading = false;
    if (j._status !== 200 || !Array.isArray(j.files)) { emit(); return; }
    S.ws.files = j.files;
    S.ws.indexed = j.indexed || [];
    S.ws.indexedSet = new Set(S.ws.indexed);
    S.ws.sig = j.sig || '';
    S.ws.truncated = !!j.truncated;
    S.ws.monorepo = j.monorepo || { tools: [], packages: [], workspaces: [] };
    S.ws.packages = j.monorepo_packages || (S.ws.monorepo && S.ws.monorepo.packages) || [];
    emit();
    if (force) {
      // Explicit Files Refresh (?refresh=1) must also revalidate the preview
      // page list and state so a newly created index.html enables Preview
      // without reopening the project.
      loadPreview(true);
      refreshState();
    }
  }, () => {
    if (epoch !== RT.sessionEpoch || sid !== S.activeSessionId) return;
    S.ws.loading = false; emit();
  });
}

function loadBackups(force) {
  const epoch = RT.sessionEpoch;
  const sid = S.activeSessionId;
  if (!S.status.root) { S.ws.backups = []; emit(); return Promise.resolve(); }
  if (!force && S.ws.backups.length && Date.now() - S.ws.backupsAt < 4000) return Promise.resolve();
  return PDC.api('/api/backups').then((j) => {
    if (epoch !== RT.sessionEpoch || sid !== S.activeSessionId) return;
    if (j._status === 200) { S.ws.backups = j.backups || []; S.ws.backupsAt = Date.now(); }
    emit();
  }, () => {});
}

function previewSrc(page, rev) {
  return '/preview/' + String(page).split('/').map(encodeURIComponent).join('/') + '?v=' + rev;
}

function loadPreview(force) {
  const epoch = RT.sessionEpoch;
  const sid = S.activeSessionId;
  if (!S.status.root) {
    if (S.ws.pages.length || S.ws.page) { S.ws.pages = []; S.ws.page = ''; emit(); }
    return Promise.resolve();
  }
  return PDC.api(force ? '/api/preview?refresh=1' : '/api/preview').then((j) => {
    if (epoch !== RT.sessionEpoch || sid !== S.activeSessionId) return;
    if (j._status !== 200 || !Array.isArray(j.files)) return;
    S.ws.pages = j.files;
    if (!j.files.length) { S.ws.page = ''; emit(); return; }
    let page = S.ws.page;
    if (!page || j.files.indexOf(page) < 0) {
      let saved = '';
      try { saved = localStorage.getItem('pedacito_preview_page') || ''; } catch (e) {}
      page = j.files.indexOf(saved) >= 0 ? saved
        : (j.files.indexOf('index.html') >= 0 ? 'index.html' : j.files[0]);
    }
    const changed = page !== S.ws.page;
    S.ws.page = page;
    if (force || changed) S.ws.previewRev++;
    emit();
  }, () => {});
}

function setPreviewPage(p) {
  S.ws.page = p;
  try { localStorage.setItem('pedacito_preview_page', p); } catch (e) {}
  emit();
}

function setPromptDraft(text, mode) {
  if (mode) S.mode = mode;
  S.drafts[S.mode] = text;
  writeDraft(text);
  try { localStorage.setItem('pedacito_mode', S.mode); } catch (e) {}
  emit();
  setTimeout(() => {
    if (inputEl) {
      inputEl.value = text;
      inputEl.focus();
      inputEl.selectionStart = inputEl.selectionEnd = text.length;
    }
  }, 30);
}

function setWsTab(t) {
  if (S.ws.tab === t && !S.ui.wsCollapsed) {
    if (t === 'files') loadFiles(true);
    else if (t === 'backups') loadBackups(true);
    else if (t === 'preview') loadPreview(true);
    else if (t === 'runner') { loadRunnerTargets(true); S.ws.runRev++; emit(); }
    else if (t === 'prompt') loadPromptReport(true);
    else if (t === 'trace') { if (RT.loadTraceView) RT.loadTraceView(); if (PDC.traceRefresh) PDC.traceRefresh(); }
    return;
  }
  S.ws.tab = t;
  S.ui.wsCollapsed = false;
  try { localStorage.setItem('pedacito_ws_tab', t); } catch (e) {}
  if (t === 'files') loadFiles();
  if (t === 'backups') loadBackups();
  if (t === 'preview') loadPreview();
  if (t === 'runner') loadRunnerTargets(true);
  if (t === 'prompt') loadPromptReport();
  if (t === 'trace' && RT.loadTraceView) RT.loadTraceView();
  if (t === 'logs' && RT.term) { RT.term.follow = S.ui.termFollow; RT.term.schedule(); }
  emit();
}

function fmtTime(t) { return t ? new Date(t * 1000).toLocaleString() : ''; }

function restoreBackup(name) {
  if (!name) { PDC.toast('There is no backup snapshot to restore.', true); return; }
  PDC.confirm('Restore \u201c' + name + '\u201d?\n\nCopies the snapshot back over the working tree. Files changed since then are overwritten; files created since stay on disk.',
    'Restore', true).then((ok) => {
      if (!ok) return;
      PDC.api('/api/restore', { snapshot: name }).then((j) => {
        PDC.toast(j.detail || (j.ok ? 'restored' : 'failed'), !j.ok);
        refreshState(); loadFiles(true); loadBackups(true);
      });
    });
}

function WorkspacePreviewTab() {
  return html`
    <div class="ws-tools">
      <select class="grow" title="page to preview" value=${S.ws.page}
              onchange=${(e) => setPreviewPage(e.target.value)}>
        ${S.ws.pages.map((p) => html`<option key=${p} value=${p}>${p}</option>`)}
      </select>
      <button class="small" title="reload the page"
              onClick=${() => loadPreview(true)}>\u27F3 Refresh</button>
      <button class="small" title="open this page in a new browser tab"
              onClick=${openPreviewTab}>\u2197 New tab</button>
    </div>
    ${S.ws.page
      ? html`<iframe id="live-preview-frame" sandbox="allow-scripts"
                     title=${'Live preview of ' + S.ws.page}
                     src=${previewSrc(S.ws.page, S.ws.previewRev)}></iframe>`
      : html`<div class="tip">No HTML pages in this project yet \u2014 create one and it shows up here.</div>`}`;
}

function WorkspacePromptTab() {
  const s = S.status;
  return html`
    <div class="ws-tools">
      <select class="grow" title="report run" value=${S.prompt.runId}
              onchange=${(e) => { S.prompt.runId = e.target.value; loadPromptReport(true); }}>
        <option value="">${PDC.t('gui.prompt.latest', null, 'latest report')}</option>
        ${S.prompt.reports.map((id) => html`<option key=${id} value=${id}>${id}</option>`)}
      </select>
      <select title="compare with" value=${S.prompt.compare}
              onchange=${(e) => { S.prompt.compare = e.target.value; loadPromptReport(true); }}>
        <option value="">${PDC.t('gui.prompt.no_compare', null, 'no comparison')}</option>
        ${S.prompt.reports.filter((id) => id !== (S.prompt.report && S.prompt.report.run_id))
          .map((id) => html`<option key=${id} value=${id}>${id}</option>`)}
      </select>
      <button class="small" disabled=${S.prompt.loading}
              onClick=${() => loadPromptReport(true)}>\u27F3 ${PDC.t('gui.prompt.refresh', null, 'Refresh')}</button>
    </div>
    ${!s.root ? html`<div class="tip">${PDC.t('gui.prompt.no_project', null, 'Open a project to inspect its prompt reports.')}</div>`
    : S.prompt.loading && !S.prompt.report ? html`<div class="tip">${PDC.t('gui.prompt.loading', null, 'Loading the prompt report\u2026')}</div>`
    : !S.prompt.report ? html`<div class="tip">${S.prompt.error || PDC.t('gui.prompt.empty', null, 'No prompt report yet \u2014 run a Task or Auto job; the report stores hashes and counts only.')}</div>`
    : (() => {
        const r = S.prompt.report;
        const sections = r.sections || [];
        const total = sections.reduce((n, x) => n + (x.token_count || 0), 0);
        const diff = S.prompt.diff;
        return html`
          <div class="prompt-summary">
            <span class="prompt-model">${r.model || '-'}</span>
            <span class="muted small-text">${r.run_id}</span>
            <span class="grow"></span>
            <span class="muted small-text">${PDC.t('gui.prompt.prefix', { count: r.prefix_message_count }, 'prefix ' + r.prefix_message_count + ' msg')} \u00B7 #${String(r.prefix_hash || '').slice(0, 12)}</span>
            <span class="prompt-total">${PDC.fmtInt(total)} ${PDC.t('gui.prompt.tokens', null, 'tokens')}</span>
          </div>
          <div class="prompt-actions">
            <span class="muted small-text">${(r.schema_actions || []).length + ' ' + PDC.t('gui.prompt.schema', null, 'actions') + ' \u00B7 ' + ((r.pruned && Object.keys(r.pruned).length) || 0) + ' ' + PDC.t('gui.prompt.pruned', null, 'pruned')}</span>
          </div>
          <div class="prompt-list">
            <div class="prompt-head">
              <span>#</span><span>${PDC.t('gui.prompt.section', null, 'section')}</span><span>${PDC.t('gui.prompt.tokens', null, 'tokens')}</span><span>${PDC.t('gui.prompt.method', null, 'method')}</span><span>${PDC.t('gui.prompt.disposition', null, 'state')}</span><span>hash</span>
            </div>
            ${sections.map((x) => html`
              <div key=${x.name} class="prompt-row" title=${x.reason || ''}>
                <span class="prompt-ord">${x.ordinal}</span>
                <span class="prompt-name">${x.name}${x.reason ? html`<span class="prompt-reason">${x.reason}</span>` : null}</span>
                <span class="prompt-num">${x.token_count == null ? '-' : PDC.fmtInt(x.token_count)}</span>
                <span class="prompt-method">${x.count_method}</span>
                <span class=${'prompt-disp ' + (x.disposition || '')}>${x.disposition}</span>
                <span class="prompt-hash mono">${'#' + String(x.content_hash || '').slice(0, 10)}</span>
              </div>`)}
          </div>
          ${r.pruned && Object.keys(r.pruned).length ? html`
            <div class="prompt-pruned">
              <b>${PDC.t('gui.prompt.pruned', null, 'pruned / dropped')}</b>
              ${Object.keys(r.pruned).map((k) => html`<div key=${k} class="prompt-pruned-row"><code>${k}</code><span>${r.pruned[k]}</span></div>`)}
            </div>` : null}
          ${diff ? html`
            <div class="prompt-diff">
              <b>${PDC.t('gui.prompt.compare', null, 'Compared with') + ' ' + diff.compare_run_id}</b>
              <span class="muted small-text">${(diff.sections.added || []).length + ' ' + PDC.t('gui.prompt.added', null, 'added') + ' \u00B7 ' + (diff.sections.removed || []).length + ' ' + PDC.t('gui.prompt.removed', null, 'removed') + ' \u00B7 ' + (diff.sections.changed || []).length + ' ' + PDC.t('gui.prompt.changed', null, 'changed') + ' \u00B7 ' + (diff.totals.delta >= 0 ? '+' : '') + diff.totals.delta + ' ' + PDC.t('gui.prompt.tokens', null, 'tokens')}</span>
              ${(diff.sections.changed || []).slice(0, 40).map((c) => html`
                <div key=${c.name} class="prompt-pruned-row"><code>${c.name}</code><span>${c.fields.join(', ')} \u00B7 ${c.before.token_count} \u2192 ${c.after.token_count}</span></div>`)}
            </div>` : null}
        `;
      })()}`;
}

function WorkspaceBackupsTab() {
  const s = S.status, j = s.job;
  const snap = S.ws.backups[0] || (s.snapshots || [])[0] || null;
  const snapName = snap ? (snap.name || snap) : '';
  return html`
    <div class="ws-tools">
      <button class="small danger" disabled=${!!j || !snapName}
              title=${snapName ? 'restore ' + snapName : 'no snapshot yet'}
              onClick=${() => restoreBackup(snapName)}>\u21BA Restore last backup</button>
      <button class="small" onClick=${() => loadBackups(true)} title="relist snapshots">\u27F3</button>
      <span class="muted small-text grow">${'backups taken before writes (' + PDC.fmtInt(S.ws.backups.length) + ')'}</span>
    </div>
    ${!S.ws.backups.length ? html`<div class="tip">No snapshots yet \u2014 direct writes and reviewed accepts back up the originals first.</div>`
    : html`<div class="ws-list">${S.ws.backups.map((b, i) => html`
      <div key=${b.name} class="wsrow" title=${b.name}>
        <span class="ws-base mono">${b.name}</span>
        ${i === 0 ? html`<span class="tag idx" title="newest snapshot">newest</span>` : null}
        <span class="muted small-text">${PDC.fmtInt(b.files)} file(s) \u00B7 ${fmtTime(b.time)}</span>
        <span class="grow"></span>
        <button class="small" disabled=${!!j} title="copy this snapshot back over the working tree"
                onClick=${() => restoreBackup(b.name)}>Restore</button>
      </div>`)}</div>`}`;
}

// ---- layout splitters & composer resizer ------------------------------------
const LAYOUT_MINS = { chat: 300, diff: 360, right: 240, maxRight: 620, splitter: 6, narrowBreakpoint: 980 };
const preferredLayout = { left: 460, right: 340, term: 220 };
try {
  const savedLayout = JSON.parse(localStorage.getItem('pedacito_layout') || '{}');
  if (savedLayout && typeof savedLayout === 'object') {
    if (Number(savedLayout.left) > 0) preferredLayout.left = Math.max(LAYOUT_MINS.chat, Math.round(Number(savedLayout.left)));
    if (Number(savedLayout.right) > 0) preferredLayout.right = Math.max(LAYOUT_MINS.right, Math.min(LAYOUT_MINS.maxRight, Math.round(Number(savedLayout.right))));
    if (Number(savedLayout.term) > 0) preferredLayout.term = Math.max(60, Math.round(Number(savedLayout.term)));
  }
} catch (e) {}

function setVar(name, px) { document.documentElement.style.setProperty(name, px + 'px'); }
function startDrag(e, onMove) {
  e.preventDefault();
  const move = (ev) => onMove(ev);
  const up = () => {
    document.body.style.userSelect = '';
    document.removeEventListener('mousemove', move);
    document.removeEventListener('mouseup', up);
    saveLayout();
  };
  document.body.style.userSelect = 'none';
  document.addEventListener('mousemove', move);
  document.addEventListener('mouseup', up);
}
function saveLayout() {
  try {
    localStorage.setItem('pedacito_layout', JSON.stringify({
      left: Math.round(preferredLayout.left) || 460,
      right: Math.round(preferredLayout.right) || 340,
      term: Math.round(preferredLayout.term) || 220,
    }));
  } catch (e) {}
}
function getPreferredLayout() { return { ...preferredLayout }; }

function computeEffectiveLayout(appWidth, diffExpanded, rightHeight) {
  const vw = typeof window !== 'undefined' ? (Number(window.innerWidth) || appWidth) : appWidth;
  if (vw <= LAYOUT_MINS.narrowBreakpoint || appWidth <= LAYOUT_MINS.narrowBreakpoint) {
    return { narrow: true, left: preferredLayout.left, right: preferredLayout.right, term: preferredLayout.term };
  }
  const avail = Math.max(0, Number(appWidth) || 0);
  let left = Math.max(LAYOUT_MINS.chat, preferredLayout.left);
  let right = Math.max(LAYOUT_MINS.right, Math.min(LAYOUT_MINS.maxRight, preferredLayout.right));
  if (diffExpanded) {
    const budget = Math.max(0, avail - LAYOUT_MINS.splitter * 2);
    const minTotal = LAYOUT_MINS.chat + LAYOUT_MINS.diff + LAYOUT_MINS.right;
    if (budget <= minTotal) {
      left = LAYOUT_MINS.chat;
      right = LAYOUT_MINS.right;
    } else {
      const maxSum = budget - LAYOUT_MINS.diff;
      if (left + right > maxSum) {
        const excess = (left + right) - maxSum;
        const leftEx = Math.max(0, left - LAYOUT_MINS.chat);
        const rightEx = Math.max(0, right - LAYOUT_MINS.right);
        const reducible = leftEx + rightEx;
        if (reducible > 0) {
          left = Math.round(left - excess * (leftEx / reducible));
          left = Math.max(LAYOUT_MINS.chat, Math.min(left, maxSum - LAYOUT_MINS.right));
          right = Math.max(LAYOUT_MINS.right, Math.min(LAYOUT_MINS.maxRight, maxSum - left));
          if (left + right > maxSum) left = Math.max(LAYOUT_MINS.chat, maxSum - right);
        }
      }
    }
  } else {
    const budget = Math.max(0, avail - LAYOUT_MINS.splitter);
    const maxRight = Math.max(LAYOUT_MINS.right, Math.min(LAYOUT_MINS.maxRight, budget - LAYOUT_MINS.chat));
    right = Math.max(LAYOUT_MINS.right, Math.min(maxRight, right));
  }
  let term = Math.max(60, preferredLayout.term);
  if (Number(rightHeight) > 0) {
    const maxTerm = Math.max(60, Math.round(Number(rightHeight) - 140));
    term = Math.max(60, Math.min(term, maxTerm));
  }
  return { narrow: false, left, right, term };
}

function syncResponsiveLayout(appEl, rightEl, dm) {
  if (typeof document === 'undefined' || !appEl) return;
  const r = appEl.getBoundingClientRect();
  const cs = typeof getComputedStyle === 'function' ? getComputedStyle(appEl) : null;
  const padX = cs ? ((parseFloat(cs.paddingLeft) || 0) + (parseFloat(cs.paddingRight) || 0)) : 0;
  const appW = Math.max(0, (r.width || window.innerWidth || 0) - padX);
  const rh = rightEl ? rightEl.getBoundingClientRect().height : 0;
  const expanded = (dm != null ? dm : appEl.getAttribute('data-diff')) === 'expanded';
  const eff = computeEffectiveLayout(appW, expanded, rh);
  if (!eff.narrow) {
    setVar('--left', eff.left);
    setVar('--right', eff.right);
    setVar('--term-h', eff.term);
  }
  setVar('--composer-h', clampComposerH(preferredComposerH));
}

function dragChat(appRef) {
  return (e) => startDrag(e, (ev) => {
    const el = appRef.current;
    if (!el) return;
    const r = el.getBoundingClientRect();
    const cs = getComputedStyle(el);
    const padL = parseFloat(cs.paddingLeft) || 0;
    const padR = parseFloat(cs.paddingRight) || 0;
    const avail = Math.max(0, r.width - padL - padR);
    const curRight = Math.max(LAYOUT_MINS.right, parseFloat(getComputedStyle(document.documentElement).getPropertyValue('--right')) || preferredLayout.right);
    const maxLeft = Math.max(LAYOUT_MINS.chat, avail - (LAYOUT_MINS.splitter * 2) - curRight - LAYOUT_MINS.diff);
    const nextLeft = Math.round(Math.max(LAYOUT_MINS.chat, Math.min(ev.clientX - r.left - padL, maxLeft)));
    preferredLayout.left = nextLeft;
    setVar('--left', nextLeft);
  });
}
function dragRight(appRef) {
  return (e) => startDrag(e, (ev) => {
    const el = appRef.current;
    if (!el) return;
    const r = el.getBoundingClientRect();
    const cs = getComputedStyle(el);
    const padL = parseFloat(cs.paddingLeft) || 0;
    const padR = parseFloat(cs.paddingRight) || 0;
    const avail = Math.max(0, r.width - padL - padR);
    const expanded = el.getAttribute('data-diff') === 'expanded';
    const curLeft = Math.max(LAYOUT_MINS.chat, parseFloat(getComputedStyle(document.documentElement).getPropertyValue('--left')) || preferredLayout.left);
    const maxRight = expanded
      ? Math.max(LAYOUT_MINS.right, Math.min(LAYOUT_MINS.maxRight, avail - (LAYOUT_MINS.splitter * 2) - curLeft - LAYOUT_MINS.diff))
      : Math.max(LAYOUT_MINS.right, Math.min(LAYOUT_MINS.maxRight, avail - LAYOUT_MINS.splitter - LAYOUT_MINS.chat));
    const nextRight = Math.round(Math.max(LAYOUT_MINS.right, Math.min(r.right - padR - ev.clientX, maxRight)));
    preferredLayout.right = nextRight;
    setVar('--right', nextRight);
  });
}
function dragTerm(paneRef) {
  return (e) => startDrag(e, (ev) => {
    if (!paneRef.current) return;
    const r = paneRef.current.getBoundingClientRect();
    const maxTerm = Math.max(60, r.height - 140);
    const nextTerm = Math.round(Math.max(60, Math.min(r.bottom - ev.clientY, maxTerm)));
    preferredLayout.term = nextTerm;
    setVar('--term-h', nextTerm);
  });
}

// ------------------------------------------------- WP-91102A Slice 2B-1 -----
// Calm workspace shell: collapsible right-hand drawer, per-panel maximize,
// per-panel pop-out and the git status bar. Shared state lives on S.ui
// (drawerCollapsed / maxPanel) so app.js only renders declaratively.

const DRAWER_KEY = 'pedacito_drawer_collapsed';
const MAX_PANELS = ['activity', 'plan', 'workspace'];
const GIT_BAR_REFRESH_MS = 20000;

function drawerPrefStored() {
  try { return localStorage.getItem(DRAWER_KEY) !== null; } catch (e) { return true; }
}

// Fire-and-forget layout persistence; the /api/gui/layout endpoint is owned by
// Slice 2A and may not exist yet -- failures are swallowed silently.
function postLayoutPrefs() {
  try {
    Promise.resolve(PDC.api('/api/gui/layout', {
      drawer_collapsed: !!S.ui.drawerCollapsed,
      maximized_panel: S.ui.maxPanel || '',
    })).catch(() => {});
  } catch (e) {}
}

// One-shot boot read of the server-side layout. localStorage (once the user
// toggles) always wins, so drawer_collapsed is applied only when the key is
// unset; any error (endpoint missing, bad JSON) is ignored.
function fetchLayoutPrefs() {
  try {
    Promise.resolve(PDC.api('/api/gui/layout')).then((j) => {
      if (!j || typeof j !== 'object' || j.ok === false) return;
      if (!drawerPrefStored() && j.drawer_collapsed !== undefined) {
        S.ui.drawerCollapsed = !!j.drawer_collapsed;
        emit();
      }
      // maximized_panel has no localStorage copy: the server value is the only
      // source, and an unknown/empty value simply means "not maximized".
      const maxp = String(j.maximized_panel || '');
      if (MAX_PANELS.indexOf(maxp) >= 0 && S.ui.maxPanel !== maxp) {
        S.ui.maxPanel = maxp;
        emit();
      }
    }, () => {});
  } catch (e) {}
}
function initLayoutSync() { fetchLayoutPrefs(); }

function initViewState() {
  if (S.ui.view) document.body.dataset.view = S.ui.view;
}

function initVvhSync() {
  if (typeof window === 'undefined' || !window.visualViewport) return;
  const syncVvh = () => {
    try {
      document.documentElement.style.setProperty('--vvh', window.visualViewport.height + 'px');
    } catch (e) {}
  };
  syncVvh();
  window.visualViewport.addEventListener('resize', syncVvh);
  window.visualViewport.addEventListener('scroll', syncVvh);
}

function syncAppLayout(appRef, rightRef, dm, popout) {
  if (dm === 'none' && S.ui.view === 'diff' && !popout) {
    S.ui.view = 'chat';
    if (typeof document !== 'undefined' && document.body) document.body.dataset.view = 'chat';
  }
  // While the right-hand drawer is collapsed the chat gets the full width --
  // recomputing against that wide app box would pick a bigger --right and
  // jump the layout when the drawer reopens.
  if (!(S.ui.drawerCollapsed && !popout)) {
    syncResponsiveLayout(appRef.current, rightRef.current, dm);
  }
}

function handleDrawerChord(e) {
  if (!e || !e.altKey || !e.shiftKey || e.ctrlKey || e.metaKey || e.repeat) return false;
  if (e.key !== 'd' && e.key !== 'D') return false;
  toggleDrawer();
  return true;
}

function handleMaxPanelEscape(e, restore) {
  if (!S.ui.maxPanel) return false;
  const el = document.activeElement;
  const typing = el && (el.tagName === 'INPUT' || el.tagName === 'TEXTAREA'
    || el.tagName === 'SELECT');
  if (typing) return false;
  e.preventDefault();
  (restore || restorePanelMax)();
  return true;
}

function toggleDrawer(force) {
  S.ui.drawerCollapsed = typeof force === 'boolean' ? force : !S.ui.drawerCollapsed;
  lsSet(DRAWER_KEY, S.ui.drawerCollapsed ? '1' : '0');
  postLayoutPrefs();
  emit();
}

function togglePanelMax(name) {
  const n = String(name || '');
  if (MAX_PANELS.indexOf(n) < 0) return;
  S.ui.maxPanel = S.ui.maxPanel === n ? '' : n;
  postLayoutPrefs();
  emit();
}

function restorePanelMax() {
  if (!S.ui.maxPanel) return;
  S.ui.maxPanel = '';
  postLayoutPrefs();
  emit();
}

// `/?popout=<panel>` standalone routes (no full shell; CSS shows only #popout).
function buildPopoutUrl(name) {
  const n = String(name || '').trim().toLowerCase();
  if (MAX_PANELS.indexOf(n) < 0) return '';
  const q = new URLSearchParams({ popout: n });
  const sid = (S.activeSessionId && S.activeSessionId !== RT.GUI_DEFAULT_SESSION)
    ? String(S.activeSessionId) : '';
  if (sid) q.set('session_id', sid);
  return '/?' + q.toString();
}

function openPanelPopout(name) {
  const url = buildPopoutUrl(name);
  if (!url) return;
  try { window.open(url, '_blank', 'noopener,noreferrer'); } catch (e) {}
}

// Maximize / pop-out button pair shared by the three right-hand panel heads.
function PanelHeadButtons(props) {
  const name = String((props && props.name) || '');
  const active = S.ui.maxPanel === name;
  const maxTitle = active ? PDC.t('gui.panel.restore', null, 'Restore')
    : PDC.t('gui.panel.maximize', null, 'Maximize');
  const popTitle = PDC.t('gui.panel.popout', null, 'Pop out');
  return html`
    <button type="button" class=${'ghost small panel-max-btn' + (active ? ' on' : '')}
            data-panel-max=${name} title=${maxTitle} aria-label=${maxTitle}
            aria-pressed=${active ? 'true' : 'false'}
            onClick=${() => togglePanelMax(name)}>\u2922</button>
    <button type="button" class="ghost small" data-panel-popout=${name}
            title=${popTitle} aria-label=${popTitle}
            onClick=${() => openPanelPopout(name)}>\u29C9</button>`;
}

function gitBarSubject(subj) {
  const t = String(subj || '').replace(/\s+/g, ' ').trim();
  return t.length > 60 ? t.slice(0, 59).trimEnd() + '\u2026' : t;
}

// Calm git status bar: 20s poll of /api/git/summary (Slice 2A), refreshed on
// project change and on job completion. Every failure leaves the bar quietly
// empty -- no console noise, no banner, no layout shift.
function GitStatusBar() {
  const st = S.status || {};
  const root = st.root || '';
  const [g, setG] = useState(null);
  const jobRef = useRef('');
  const fetchGit = () => {
    try {
      Promise.resolve(PDC.api('/api/git/summary')).then((j) => {
        setG(j && typeof j === 'object' && j.ok !== false
          && typeof j.is_git === 'boolean' ? j : null);
      }, () => setG(null));
    } catch (e) { setG(null); }
  };
  useEffect(() => {
    if (!root) { setG(null); return undefined; }
    setG(null);
    fetchGit();
    const t = setInterval(fetchGit, GIT_BAR_REFRESH_MS);
    return () => clearInterval(t);
  }, [root]);
  useEffect(() => {
    const jid = (st.job && st.job.id) ? String(st.job.id) : '';
    if (!jid && jobRef.current) fetchGit();   // S.status.job transitioned to null
    jobRef.current = jid;
  }, [(st.job && st.job.id) ? String(st.job.id) : '']);
  if (!root) return null;
  const isGit = !!(g && g.is_git);
  const ahead = g ? Number(g.ahead) || 0 : 0;
  const behind = g ? Number(g.behind) || 0 : 0;
  const dirty = g ? Number(g.dirty_count) || 0 : 0;
  const detached = !!(g && (g.detached || !g.branch));
  return html`
    <div class="git-status-bar" id="gitStatusBar" role="status"
         aria-label=${PDC.t('gui.git.bar.label', null, 'Git workspace status')}
         data-git=${isGit ? 'repo' : 'none'}>
      ${g === null ? null : !isGit ? html`
        <span class="git-bar-none">${PDC.t('gui.git.bar.non_git', null, 'Not a git repository')}</span>`
      : html`
        <span class="git-bar-branch" title=${detached
          ? PDC.t('gui.git.bar.detached', null, 'detached HEAD')
          : String(g.branch || '')}>${detached
          ? PDC.t('gui.git.bar.detached', null, 'detached HEAD')
          : String(g.branch || '')}</span>
        ${ahead > 0 ? html`<span class="git-bar-arrow git-bar-ahead"
            title=${PDC.t('gui.git.bar.ahead', { n: ahead }, ahead + ' ahead')}>\u2191${ahead}</span>` : null}
        ${behind > 0 ? html`<span class="git-bar-arrow git-bar-behind"
            title=${PDC.t('gui.git.bar.behind', { n: behind }, behind + ' behind')}>\u2193${behind}</span>` : null}
        <span class="git-bar-dirty" id="gitDirtyCount">${dirty > 0
          ? PDC.t('gui.git.bar.dirty', { n: dirty }, dirty + ' changed')
          : PDC.t('gui.git.bar.clean', null, 'Clean')}</span>
        <span class="git-bar-commit" title=${PDC.t('gui.git.bar.commit', null, 'Latest commit')}>
          ${String(g.head_short || '')}${g.head_subject
            ? ' ' + gitBarSubject(g.head_subject) : ''}</span>`}
    </div>`;
}

let composerH = 110;
let preferredComposerH = 110;
try {
  const stored = parseInt(localStorage.getItem('pedacito_composer_height') || '', 10);
  if (stored) {
    composerH = stored;
    preferredComposerH = Math.max(64, stored);
  }
} catch (e) {}
function clampComposerH(px) {
  const vvH = (typeof window !== 'undefined' && window.visualViewport && Number(window.visualViewport.height)) || 0;
  const winH = (typeof window !== 'undefined' && Number(window.innerHeight)) || 800;
  const vh = Math.max(200, vvH > 0 ? Math.min(vvH, winH || vvH) : winH);
  const minH = vh <= 500 ? 40 : 64;
  const maxH = vh <= 500 ? Math.max(40, Math.round(vh * 0.25)) : Math.max(64, Math.round(vh * 0.45));
  return Math.max(minH, Math.min(Math.round(px), maxH));
}
function setComposerH(px, save) {
  composerH = clampComposerH(px);
  if (save) preferredComposerH = Math.max(64, Math.round(px));
  setVar('--composer-h', composerH);
  const el = $('input');
  if (el) el.style.height = '';
  if (save) {
    try { localStorage.setItem('pedacito_composer_height', String(preferredComposerH)); } catch (e) {}
  }
}
function composerHeightNow() {
  const el = $('input');
  return (el && el.offsetHeight) || composerH;
}
function dragComposer(e) {
  e.preventDefault();
  const el = e.currentTarget;
  const start = composerHeightNow(), y0 = e.clientY;
  const move = (ev) => {
    el.classList.add('dragging');
    setComposerH(start + (y0 - ev.clientY));
  };
  const up = () => {
    el.classList.remove('dragging');
    document.body.style.userSelect = '';
    document.removeEventListener('mousemove', move);
    document.removeEventListener('mouseup', up);
    setComposerH(composerHeightNow(), true);
  };
  document.body.style.userSelect = 'none';
  document.addEventListener('mousemove', move);
  document.addEventListener('mouseup', up);
}
function toggleComposer() { setComposerH(composerHeightNow() >= 200 ? 96 : 320, true); }
function setView(v) {
  S.ui.view = v;
  document.body.dataset.view = v;
  emit();
}

// ---- dropdown menus ---------------------------------------------------------
function placeDropdown(wrap, menu) {
  const btn = wrap ? (wrap.querySelector('.menubtn') || wrap.querySelector('button') || wrap) : null;
  if (!btn || !menu) return;
  const r = btn.getBoundingClientRect();
  const vw = window.innerWidth;
  const pad = 8, gap = 4;
  const mw = menu.offsetWidth || 230;
  let left = r.right - mw;
  left = Math.max(pad, Math.min(left, vw - mw - pad));
  menu.style.left = Math.round(left) + 'px';
  menu.style.right = 'auto';
  menu.style.bottom = 'auto';
  const top = r.bottom + gap;
  menu.style.top = Math.round(top) + 'px';
  menu.style.setProperty('--menu-top', Math.round(top) + 'px');
}

function handleTablistKeyDown(e, opts) {
  if (!e || e.ctrlKey || e.metaKey || e.altKey) return;
  const key = e.key;
  if (key !== 'ArrowLeft' && key !== 'ArrowRight' && key !== 'Home' && key !== 'End') return;
  const list = e.currentTarget;
  if (!list || !list.querySelectorAll) return;
  const tabs = Array.from(list.querySelectorAll('[role="tab"]:not(:disabled)'))
    .filter((el) => !el.hidden && !el.closest('[hidden]'));
  if (!tabs.length) return;
  const cur = (e.target && e.target.closest) ? e.target.closest('[role="tab"]') : null;
  let idx = cur ? tabs.indexOf(cur) : tabs.findIndex((el) => el.getAttribute('aria-selected') === 'true');
  if (idx < 0) idx = 0;
  let nextIdx = idx;
  if (key === 'ArrowRight') nextIdx = (idx + 1) % tabs.length;
  else if (key === 'ArrowLeft') nextIdx = (idx - 1 + tabs.length) % tabs.length;
  else if (key === 'Home') nextIdx = 0;
  else if (key === 'End') nextIdx = tabs.length - 1;
  const next = tabs[nextIdx];
  if (!next) return;
  e.preventDefault();
  e.stopPropagation();
  tabs.forEach((t) => { t.tabIndex = (t === next ? 0 : -1); });
  try { next.focus({ preventScroll: true }); } catch (err) { try { next.focus(); } catch (e2) {} }
  if (opts && typeof opts.onSelect === 'function') opts.onSelect(next, nextIdx);
  else next.click();
}

function Menu(props) {
  const [open, setOpen] = useState(false);
  const wrapRef = useRef(null);
  const dropRef = useRef(null);
  useEffect(() => {
    if (!open) return;
    const closeOn = (e) => { if (wrapRef.current && !wrapRef.current.contains(e.target)) setOpen(false); };
    const onKey = (e) => {
      if (e.key === 'Escape') {
        e.preventDefault();
        setOpen(false);
        const btn = wrapRef.current && wrapRef.current.querySelector('.menubtn button, .menubtn [tabindex], button');
        if (btn && typeof btn.focus === 'function') { try { btn.focus({ preventScroll: true }); } catch (err) {} }
      }
    };
    const t = setTimeout(() => document.addEventListener('mousedown', closeOn), 0);
    document.addEventListener('keydown', onKey);
    return () => { clearTimeout(t); document.removeEventListener('mousedown', closeOn); document.removeEventListener('keydown', onKey); };
  }, [open]);
  useEffect(() => {
    const trigger = wrapRef.current?.querySelector('.menubtn button');
    if (trigger) trigger.setAttribute('aria-expanded', String(open));
    if (open) placeDropdown(wrapRef.current, dropRef.current);
  }, [open, props.children]);
  const navigate = (e) => {
    if (!['ArrowDown', 'ArrowUp', 'Home', 'End'].includes(e.key)) return;
    e.preventDefault();
    if (!open) setOpen(true);
    requestAnimationFrame(() => {
      const buttons = [...(dropRef.current?.querySelectorAll('button:enabled') || [])];
      const i = buttons.indexOf(document.activeElement);
      const last = buttons.length - 1;
      const next = e.key === 'Home' ? 0 : e.key === 'End' ? last
        : e.key === 'ArrowUp' ? (i <= 0 ? last : i - 1) : (i + 1) % buttons.length;
      buttons[next]?.focus();
    });
  };
  return html`
    <span class="menuwrap" ref=${wrapRef} onKeyDown=${navigate}>
      <span class="menubtn" onClick=${() => setOpen(!open)}>${props.button}</span>
      ${open ? html`<div class="dropdown" role="menu" ref=${dropRef} onClick=${() => setOpen(false)}>${props.children}</div>` : null}
    </span>`;
}
function MenuItem(props) {
  return html`<button class="menuitem" role="menuitem" disabled=${!!props.disabled} title=${props.title || ''}
                       onClick=${() => { if (!props.disabled) props.action(); }}>${props.label}</button>`;
}

// ---- @session:<id> context suggest helper -----------------------------------
const SESSION_PICK_TTL_MS = 15000;
let sessionPickCache = { at: 0, root: '', rows: [] };

function sessionPickItems(query) {
  const want = String(query || '').trim().toLowerCase();
  const root = String((S.status && S.status.root) || '');
  const fresh = Date.now() - sessionPickCache.at < SESSION_PICK_TTL_MS
    && sessionPickCache.root === root;
  const load = fresh ? Promise.resolve(sessionPickCache.rows)
    : PDC.api('/api/sessions').then((j) => {
      // WP-91103B Defect 3: child subagent sessions nest under their parent
      // in the sidebar/cards only -- they never project as top-level session
      // picks (or tabs) in any live listing.
      const rows = ((j && j.sessions) || [])
        .filter((s) => !s.archived && !s.is_subagent)
        .map((s) => ({
          kind: 'session',
          label: s.title || s.session_id,
          insert: '@session:' + s.session_id,
          detail: (s.mode || 'chat') + ' \u00B7 ' + s.session_id,
        }));
      sessionPickCache = { at: Date.now(), root, rows };
      return rows;
    }, () => []);
  return load.then((rows) => rows.filter((x) => (
    String(x.label) + ' ' + String(x.detail)).toLowerCase().indexOf(want) >= 0).slice(0, 8));
}

const RESTART_POLL_INTERVAL_MS = 250;
const RESTART_POLL_TIMEOUT_MS = 15000;
function pollServerAfterRestart() {
  const started = Date.now();
  const poll = () => {
    PDC.api('/api/state').then((j) => {
      if (j && j._status === 200 && !(j.update_run && j.update_run.ok)) {
        window.location.reload();
        return;
      }
      retry();
    }, retry);
  };
  const retry = () => {
    if (Date.now() - started >= RESTART_POLL_TIMEOUT_MS) {
      S.ui.restarting = false;
      emit();
      PDC.toast(PDC.t('gui.update.restart_timeout', null,
        'Pedacito did not reconnect in time. Reload the page to try again.'), true);
      return;
    }
    setTimeout(poll, RESTART_POLL_INTERVAL_MS);
  };
  setTimeout(poll, RESTART_POLL_INTERVAL_MS);
}

function UpdateBanner() {
  const info = S.status.update;
  const run = S.status.update_run || {};
  const manual = S.ui.updateManual || '';
  const dismissed = S.ui.updateDismissed;
  const restarting = !!S.ui.restarting;
  const showBanner = !!(info && info.update_available
    && (!dismissed || isNewerVersion(info.latest, dismissed)));
  const showRun = !S.ui.updateRunHidden
    && !!(run.running || run.ok === true || run.ok === false || manual);
  if (!showBanner && !showRun) return null;
  const startUpgrade = () => {
    S.ui.updateManual = '';
    S.ui.updateRunHidden = false;
    PDC.api('/api/update/run', {}).then((j) => {
      if (j.ok) { S.ui.updateDrawerOpen = true; refreshState(); }
      else {
        S.ui.updateManual = j.detail || 'Upgrade unavailable.';
        S.ui.updateDrawerOpen = true; emit();
      }
    }, () => PDC.toast('Could not start the upgrade.', true));
  };
  const beginRestarting = () => {
    S.ui.restarting = true;
    emit();
    PDC.toast(PDC.t('gui.update.restarting', null, 'Restarting Pedacito…'));
    pollServerAfterRestart();
  };
  const restart = () => {
    if (S.ui.restarting) return;
    S.ui.restarting = true;
    emit();
    const failed = (j) => {
      S.ui.restarting = false;
      emit();
      PDC.toast((j && j.detail) || 'Could not restart.', true);
    };
    PDC.api('/api/update/restart', { prepare: true }).then((j) => {
      if (!j || !j.ok) return failed(j);
      if (!j.confirm) return beginRestarting(); // Windows already spawned.
      // Only the confirmation can lose its socket to a successful exec.
      return PDC.api('/api/update/restart', { confirm: j.confirm }).then(
        (result) => result && result.ok ? beginRestarting() : failed(result),
        beginRestarting);
    }).catch(() => failed());
  };
  const stopUpgrade = () => {
    PDC.api('/api/update/cancel', {}).then((j) => {
      if (!j.ok) PDC.toast(j.detail || 'Could not stop the upgrade.', true);
      refreshState();
    }, () => PDC.toast('Could not stop the upgrade.', true));
  };
  const runLabel = run.running ? PDC.t('gui.update.upgrading', null, 'Upgrading\u2026')
    : run.ok === true ? PDC.t('gui.update.finished', null, 'Upgrade finished')
    : run.ok === false ? PDC.t('gui.update.failed', null, 'Upgrade failed') : PDC.t('gui.update.upgrade', null, 'Upgrade');
  const runNote = restarting ? PDC.t('gui.update.restarting', null, 'Restarting Pedacito…')
    : run.running ? (run.command || []).join(' ')
    : run.ok === true ? PDC.t('gui.update.restart_note', null, 'Restart Pedacito to run the new version.')
    : run.ok === false ? (run.detail || PDC.t('gui.update.see_output', null, 'See the output below.'))
    : manual;
  return html`
    <div id="updateNotice" role="status" aria-live="polite">
      ${showBanner ? html`
        <div class="update-head">
          <span>\u2B06 ${PDC.t('gui.update.available', { version: info.latest }, 'Pedacito v' + info.latest + ' is available')}</span>
          <span class="grow">${PDC.t('gui.update.current', { version: info.current }, '(you have ' + info.current + ')')}</span>
          <button class="small primary" disabled=${!!run.running || restarting}
                  title=${PDC.t('gui.update.run_title', null, 'run the detected upgrade command')}
                  onClick=${startUpgrade}>${PDC.t('gui.update.btn', null, 'Update')}</button>
          <button class="ghost small" title=${PDC.t('gui.update.dismiss_title', null, 'hide this notice until a newer release')}
                  onClick=${() => { S.ui.updateDismissed = info.latest; writeUpdateDismissed(info.latest); emit(); }}>${PDC.t('gui.dismiss', null, 'Dismiss')}</button>
        </div>` : null}
      ${showRun ? html`
        <div class="update-run">
          <div class="update-head">
            <span>${runLabel}</span>
            <span class="grow">${runNote}</span>
            ${run.ok === true && !run.running ? html`
              <button class="small primary" disabled=${restarting} onClick=${restart}>${restarting ? PDC.t('gui.update.restarting', null, 'Restarting Pedacito…') : PDC.t('gui.update.restart', null, 'Restart Pedacito')}</button>` : null}
            ${run.running ? html`
              <button class="small danger" disabled=${!!run.cancelling}
                      title=${PDC.t('gui.update.stop_title', null, 'stop the upgrade process and its children')}
                      onClick=${stopUpgrade}>${run.cancelling ? PDC.t('gui.stopping', null, 'Stopping\u2026') : PDC.t('gui.stop', null, 'Stop')}</button>` : null}
            <button class="ghost small"
                    onClick=${() => { S.ui.updateDrawerOpen = !S.ui.updateDrawerOpen; emit(); }}>
              ${S.ui.updateDrawerOpen ? PDC.t('gui.update.hide_output', null, 'Hide output') : PDC.t('gui.update.show_output', null, 'Show output')}</button>
            ${!run.running ? html`
              <button class="ghost small" title=${PDC.t('gui.update.close_title', null, 'hide this upgrade panel')}
                      onClick=${() => { S.ui.updateRunHidden = true; S.ui.updateManual = ''; emit(); }}>${PDC.t('common.close', null, 'Close')}</button>` : null}
          </div>
          ${run.ok === false && info && info.instructions ? html`
            <p class="update-manual">${info.instructions}</p>` : null}
          ${S.ui.updateDrawerOpen ? html`
            <pre class="update-out">${run.output || manual || PDC.t('gui.update.no_output', null, '(no output yet)')}</pre>` : null}
        </div>` : null}
    </div>`;
}

function ShellAlerts({ dm, isNarrow }) {
  const s = S.status || {};
  const alerts = [];
  const pp = s.pending_permission;
  if (pp) {
    const label = pp.action_summary || pp.detail || pp.category || '';
    alerts.push(html`
      <div class="shell-alert shell-alert-warn" id="permAlertBanner" role="status">
        <b>${PDC.t('gui.alerts.pending_permission', null, 'Permission approval pending')}</b>
        ${label ? html`<span class="grow shell-alert-msg">${label}</span>` : html`<span class="grow"></span>`}
        <button type="button" class="small primary"
                onClick=${() => syncPermissionModal(s)}>${PDC.t('gui.alerts.review_permission', null, 'Review')}</button>
      </div>`);
  }
  if (s.review && s.review.pending && isNarrow && S.ui.view === 'right') {
    const fileCnt = (s.review.files || []).filter((f) => !f.source).length;
    alerts.push(html`
      <div class="shell-alert shell-alert-warn" id="reviewAlertBanner" role="region"
           aria-label=${PDC.t('gui.diff.review_staged', null, 'Review staged')}>
        <b>${PDC.t('gui.diff.review_staged', null, 'Review staged')}</b>
        <span class="grow shell-alert-msg">${fileCnt ? fileCnt + ' ' + PDC.t('gui.files_unit', null, 'file(s)') : ''}</span>
        <button type="button" class="small primary" disabled=${!!S.ui.reviewBusy}
                onClick=${() => decide('apply')}>${S.ui.reviewBusy ? PDC.t('gui.diff.applying', null, 'Applying\u2026') : PDC.t('gui.diff.accept', null, 'Apply')}</button>
        <button type="button" class="small danger" disabled=${!!S.ui.reviewBusy}
                onClick=${() => decide('reject')}>${PDC.t('gui.diff.reject', null, 'Reject')}</button>
        <button type="button" class="small ghost"
                onClick=${() => { S.ui.diffOpen = true; setView('diff'); emit(); }}>${PDC.t('gui.diff.open_review', null, 'Open review')}</button>
      </div>`);
  }
  const rawErr = (!s.job && s.error) ? String(s.error)
    : (!s.job && s.last_job_error) ? String(s.last_job_error)
    : (!s.job && s.last_turn_failure && s.last_turn_failure.error) ? String(s.last_turn_failure.error) : '';
  const errLine = rawErr ? rawErr.split('\n')[0].trim() : '';
  if (errLine && S.ui.dismissedError !== errLine) {
    alerts.push(html`
      <div class="shell-alert shell-alert-err" id="errorAlertBanner" role="alert">
        <span class="grow shell-alert-msg">${errLine}</span>
        <button type="button" class="ghost small"
                onClick=${() => { S.ui.dismissedError = errLine; emit(); }}>${PDC.t('gui.alerts.dismiss_error', null, 'Dismiss')}</button>
      </div>`);
  }
  const rr = s.resumable_run;
  if (!s.job && rr && rr.available && rr.requires_explicit_action) {
    // WP-91104: a timeout stop reads as the explicit copy ("Timed out after
    // Xs waiting on model" / "Reached max_task_seconds (Xs)"), never an
    // opaque "cancelled"; every other stop keeps its own reason text.
    const rrReason = String(rr.reason || '');
    const rrSeconds = (rrReason.match(/[(=\s](\d+(?:\.\d+)?)s?\)/) || [])[1] || '';
    const rrTimeout = /progress_timeout|server_stall|no response or token progress/i.test(rrReason)
      ? PDC.t('timeout.progress', { seconds: rrSeconds }, 'Timed out after ' + (rrSeconds || '?') + 's waiting on model')
      : /max_task_seconds|wall clock/i.test(rrReason)
        ? PDC.t('timeout.max_task_seconds', { seconds: rrSeconds }, 'Reached max_task_seconds (' + (rrSeconds || '?') + 's)')
        : '';
    alerts.push(html`
      <div class="shell-alert shell-alert-warn" id="resumeRunBanner" role="status">
        <b>${rrTimeout || PDC.t('gui.alerts.resume_available', null, 'Previous run was interrupted')}</b>
        <span class="grow shell-alert-msg">${String(rrTimeout ? (rr.title || '') : (rr.reason || rr.title || ''))}</span>
        <button type="button" class="small primary" disabled=${!!S.ui.resumeBusy}
                onClick=${() => {
                  if (S.ui.resumeBusy) return;
                  S.ui.resumeBusy = true;
                  emit();
                  PDC.api('/api/run/resume', { explicit: true }).then((j) => {
                    S.ui.resumeBusy = false;
                    if (!j || j.ok === false) {
                      PDC.toast((j && (j.detail || j.error)) || 'Resume refused.', true);
                      emit();
                      return;
                    }
                    refreshState();
                  }, () => {
                    S.ui.resumeBusy = false;
                    PDC.toast('Resume failed \u2014 the GUI server did not answer.', true);
                    emit();
                  });
                }}>${PDC.t('resume.action', null, PDC.t('gui.alerts.resume', null, 'Resume'))}</button>
      </div>`);
  }
  const costWarn = String(s.cost_warning || s.budget_warning || '');
  const budgetStopped = !s.job && (s.terminal_status === 'budget' || s.terminal_status === 'budget_exceeded');
  const tele = s.telemetry || {};
  const ctxPct = Number(tele.context_utilization_pct || 0);
  const highCtx = ctxPct >= 85;
  if (costWarn || budgetStopped || highCtx) {
    const costMsg = costWarn
      || (budgetStopped ? (errLine || PDC.t('gui.alerts.cost_warning', null, 'Budget / cost warning')) : '')
      || (highCtx ? PDC.t('gui.alerts.context_high', { pct: Math.round(ctxPct) }, 'Context usage at ' + Math.round(ctxPct) + '%') : '');
    alerts.push(html`
      <div class="shell-alert shell-alert-warn" id="costAlertBanner" role="status">
        <b>${PDC.t('gui.alerts.cost_warning', null, 'Budget / cost warning')}</b>
        <span class="grow shell-alert-msg">${costMsg}</span>
      </div>`);
  }
  if (!alerts.length) return null;
  return html`<div id="shellAlerts" class="shell-alerts">${alerts}</div>`;
}

// ---- WP-9902 Part A: live running token/USD telemetry helpers ---------------
// Defensive reader for the additive backend `live_telemetry` contract:
//   {running, tokens:{input, cached, output, reasoning, total},
//    subagent_tokens, cost_usd, subagent_cost_usd, inclusive_cost_usd,
//    cap_usd, remaining_usd, turn:{tokens_in, tokens_out, cost_usd}}
// Older status shapes (flat `usage` counters, job-carried payloads, SSE
// `usage`/`live_telemetry` events cached in `S.liveTelemetry`) are tolerated;
// a missing field is never an error and never renders a fake number.
function liveTelemetryOf() {
  const s = S.status || {};
  // Pick the richest snapshot across the SSE cache and the latest status/job
  // poll (own call updates arrive via SSE; subagent ledger spend arrives via
  // the active-job status refresh, so neither source may shadow the other
  // with a smaller/older mid-run total).
  const liveScore = (c) => {
    if (!c || typeof c !== 'object' || Array.isArray(c)) return -1;
    const tk = (c.tokens && typeof c.tokens === 'object') ? c.tokens : {};
    const st = c.subagent_tokens;
    const total = Number(tk.total || (Number(tk.input || 0) + Number(tk.output || 0)) || 0);
    const subt = (st && typeof st === 'object')
      ? Number(st.total || (Number(st.input || 0) + Number(st.output || 0)) || 0)
      : Number(st || 0);
    // WP-91103B: the newer/richest snapshot must win -- counters the older
    // shapes lack (fresh input, cache write, call/subagent counts) count in.
    const fresh = Number(tk.fresh_input || tk.fresh_input_tokens
      || c.fresh_input_tokens || 0);
    const cw = Number(tk.cache_write || tk.cache_write_tokens
      || c.cache_write_tokens || 0);
    const calls = Number(c.call_count || c.calls || 0);
    const subs = Number(c.active_subagent_count || 0);
    const cost = Number(c.inclusive_cost_usd != null ? c.inclusive_cost_usd
      : (Number(c.inclusive_session_cost_usd || 0)
        + Number(c.cost_usd || 0) + Number(c.subagent_cost_usd || 0))) || 0;
    return total + subt + fresh + cw + calls + subs
      + Math.round(cost * 1000000) + (c.running ? 0.5 : 0);
  };
  const cands = [S.liveTelemetry, s.live_telemetry, s.job && s.job.live_telemetry];
  let raw = null;
  let bestScore = -1;
  for (const c of cands) {
    const sc = liveScore(c);
    if (sc > bestScore) { raw = c; bestScore = sc; }
  }
  const num = (v) => {
    if (v == null || v === '') return 0;
    const n = Number(v);
    return Number.isFinite(n) && n > 0 ? n : 0;
  };
  const tk = (raw && raw.tokens && typeof raw.tokens === 'object') ? raw.tokens : {};
  const pick = (src, keys) => {
    for (const k of keys) { const v = src ? src[k] : null; if (num(v)) return num(v); }
    return 0;
  };
  // Presence flags: a real 0 from the backend stays a real 0 (rendered),
  // a key the backend never sent is omitted (never faked).
  const rawKeySet = new Set();
  const addKeys = (o, pfx) => {
    if (o && typeof o === 'object' && !Array.isArray(o)) {
      Object.keys(o).forEach((k) => rawKeySet.add(pfx + k));
    }
  };
  addKeys(raw, '');
  addKeys(tk, 'tokens.');
  const hasKey = (...keys) => keys.some((k) => rawKeySet.has(k));
  const usage = (s.usage && typeof s.usage === 'object') ? s.usage : {};
  const input = pick(tk, ['input', 'prompt_tokens', 'tokens_in'])
    || pick(raw, ['input_tokens', 'tokens_in']) || num(usage.tokens_in);
  const freshInput = pick(tk, ['fresh_input', 'fresh_input_tokens', 'fresh'])
    || pick(raw, ['fresh_input_tokens', 'fresh_input']);
  const cached = pick(tk, ['cached', 'cached_tokens'])
    || pick(raw, ['cached_tokens']) || num(usage.cached_tokens);
  const cacheWrite = pick(tk, ['cache_write', 'cache_write_tokens'])
    || pick(raw, ['cache_write_tokens', 'cache_write']);
  const output = pick(tk, ['output', 'completion_tokens', 'tokens_out'])
    || pick(raw, ['output_tokens', 'tokens_out']) || num(usage.tokens_out);
  const reasoning = pick(tk, ['reasoning', 'reasoning_tokens'])
    || pick(raw, ['reasoning_tokens']);
  const total = pick(tk, ['total', 'total_tokens'])
    || pick(raw, ['total_tokens']) || (input + output + reasoning);
  // Slice 5A contract: `subagent_tokens` is a token bucket object
  // ({input, cached, output, reasoning, total}); a bare number is tolerated.
  const subRaw = raw && raw.subagent_tokens;
  const subagentTokens = subRaw && typeof subRaw === 'object'
    ? (num(subRaw.total) || (num(subRaw.input) + num(subRaw.output)))
    : (num(subRaw) || num(raw && raw.subagent_token_total));
  const costUsd = num(raw && raw.cost_usd) || num(usage.cost_usd);
  const subagentCost = num(raw && raw.subagent_cost_usd);
  const inclusive = num(raw && raw.inclusive_cost_usd) || (costUsd + subagentCost);
  // WP-91103B Resume continuity: the snapshot may carry the CUMULATIVE
  // session spend (prior spend carried across Resume + this run) and the
  // remaining session budget. Show the cumulative truth -- never let a
  // fresh-run snapshot reset the visible spend to $0.00 or the cap to full.
  const sessionCost = num(raw && raw.session_cost_usd);
  const inclusiveSession = num(raw && raw.inclusive_session_cost_usd);
  const priorSpend = num(raw && (raw.prior_spend_usd != null
    ? raw.prior_spend_usd : raw.prior_cost_usd));
  const shownInclusive = Math.max(inclusive, inclusiveSession,
    priorSpend, sessionCost ? sessionCost + subagentCost : 0);
  const cap = num(raw && raw.cap_usd);
  const hasCap = !!(cap > 0 && raw && raw.cap_usd != null);
  let remaining;
  if (raw && raw.remaining_session_budget_usd != null) {
    remaining = Math.max(0, Number(raw.remaining_session_budget_usd) || 0);
  } else if (raw && raw.remaining_usd != null) {
    remaining = Math.max(0, Number(raw.remaining_usd) || 0);
    if (shownInclusive > inclusive && hasCap) {
      // The flat remaining belongs to the run-scoped spend; keep it honest
      // against the cumulative view when a prior spend exists.
      remaining = Math.max(0, Math.min(remaining, cap - shownInclusive));
    }
  } else {
    remaining = hasCap ? Math.max(0, cap - shownInclusive) : 0;
  }
  const turn = (raw && raw.turn && typeof raw.turn === 'object') ? raw.turn : {};
  const turnIn = num(turn.tokens_in);
  const turnOut = num(turn.tokens_out);
  const turnCost = num(turn.cost_usd);
  // WP-91103B additive counters (Slice 5A shared contract; bucket OR flat).
  const calls = num(raw && (raw.call_count != null ? raw.call_count : raw.calls))
    || num(usage.calls);
  const activeSubs = num(raw && raw.active_subagent_count);
  const cacheHit = num(raw && raw.cache_hit_pct);
  const ctxPct = num(raw && raw.context_fill_pct)
    || num(raw && raw.context_utilization_pct);
  const tokPerSec = num(raw && (raw.tok_per_sec != null ? raw.tok_per_sec
    : raw.tokens_per_sec));
  const contextTokens = num(raw && raw.context_tokens);
  const contextWindow = num(raw && raw.context_window);
  const running = raw && raw.running != null ? !!raw.running : !!(s.job);
  const hasData = !!(total || shownInclusive || turnIn + turnOut
    || subagentTokens || freshInput || cacheWrite || calls || activeSubs);
  return { running, input, freshInput, cached, cacheWrite, output, reasoning,
    total, subagentTokens, costUsd, subagentCost, inclusive,
    shownInclusive, sessionCost, priorSpend, cap, hasCap, remaining,
    turnIn, turnOut, turnCost, calls, activeSubs, cacheHit, ctxPct,
    tokPerSec, contextTokens, contextWindow,
    hasFresh: hasKey('tokens.fresh_input', 'tokens.fresh_input_tokens',
      'fresh_input_tokens', 'fresh_input') || freshInput > 0,
    hasCacheWrite: hasKey('tokens.cache_write', 'tokens.cache_write_tokens',
      'cache_write_tokens', 'cache_write') || cacheWrite > 0,
    hasCalls: hasKey('call_count', 'calls') || calls > 0,
    hasActiveSubs: hasKey('active_subagent_count') || activeSubs > 0,
    hasCacheHit: hasKey('cache_hit_pct') || cacheHit > 0,
    hasCtxPct: hasKey('context_fill_pct', 'context_utilization_pct') || ctxPct > 0,
    hasTokPerSec: hasKey('tok_per_sec', 'tokens_per_sec') || tokPerSec > 0,
    hasData };
}

function liveTokenText(lt) {
  const parts = [];
  if (lt.freshInput) {
    parts.push(PDC.fmtTokens(lt.freshInput) + ' '
      + PDC.t('gui.tele.live_fresh', null, 'fresh'));
  }
  parts.push(
    PDC.fmtTokens(lt.input) + ' ' + PDC.t('gui.tele.live_in', null, 'in'),
    PDC.fmtTokens(lt.cached) + ' ' + PDC.t('gui.tele.live_cached', null, 'cached'),
    PDC.fmtTokens(lt.output) + ' ' + PDC.t('gui.tele.live_out', null, 'out'),
  );
  if (lt.reasoning) parts.push(PDC.fmtTokens(lt.reasoning) + ' '
    + PDC.t('gui.tele.live_reasoning', null, 'reasoning'));
  return parts.join(' \u00B7 ');
}

function liveCostText(lt) {
  let own = '$' + lt.costUsd.toFixed(4);
  if (lt.subagentCost) own += ' + $' + lt.subagentCost.toFixed(4) + ' '
    + PDC.t('gui.tele.live_agents', null, 'agents');
  // WP-91103B: when a prior spend was carried across Resume the strip shows
  // the cumulative session spend, never a run-local $0.0000 reset.
  const shown = Math.max(lt.inclusive, lt.shownInclusive || 0);
  if (shown !== lt.inclusive && lt.priorSpend) {
    own += ' \u00B7 ' + PDC.t('gui.tele.live_prior', { usd: lt.priorSpend.toFixed(4) },
      'incl. $' + lt.priorSpend.toFixed(4) + ' prior');
  }  return own + ' \u00B7 $' + shown.toFixed(4) + ' '
    + PDC.t('gui.tele.live_inclusive', null, 'incl.');
}

// WP-9902 Part A: a vertical mouse wheel over the horizontal tab track must
// scroll the tabs (native horizontal scrollers ignore deltaY), but only when
// the track can actually scroll — the page keeps its own vertical scroll.
function wheelSessionTabs(e) {
  const el = e && e.currentTarget;
  if (!el || !el.scrollWidth) return;
  if (Math.abs(e.deltaY) <= Math.abs(e.deltaX)) return;
  const max = el.scrollWidth - el.clientWidth;
  if (max <= 0) return;
  e.preventDefault();
  el.scrollLeft += e.deltaY;
}

// The strip subscribes to the live SSE stream itself so a mid-run update
// paints without a full refreshState round-trip (never blind mid-run).
function LiveTelemetryStrip() {
  useEffect(() => {
    const es = RT.es;
    if (!es || typeof es.addEventListener !== 'function') return undefined;
    const fn = (e) => {
      try {
        const d = JSON.parse(e.data);
        const cand = d && (typeof d.live_telemetry === 'object' ? d.live_telemetry
          : (d.tokens != null || d.cost_usd != null ? d : null));
        if (cand && typeof cand === 'object') {
          if (JSON.stringify(cand) !== JSON.stringify(S.liveTelemetry || {})) {
            S.liveTelemetry = cand;
            emit();
          }
        }
      } catch (err) {}
    };
    es.addEventListener('live_telemetry', fn);
    es.addEventListener('usage', fn);
    return () => {
      try { es.removeEventListener('live_telemetry', fn); } catch (err) {}
      try { es.removeEventListener('usage', fn); } catch (err) {}
    };
  }, [RT.es]);
  const lt = liveTelemetryOf();
  // While a job is running, keep the cumulative/subagent ledger projection
  // fresh even when the only new spend happened inside a delegated child
  // (parent status polls otherwise run every 2.5s).
  useEffect(() => {
    if (!lt.running) return undefined;
    const id = setInterval(() => { if (!document.hidden) refreshState(); }, 1000);
    return () => clearInterval(id);
  }, [lt.running]);
  if (S.ui && S.ui.popout) return null; // pop-out windows hide the main footer
  if (!lt.hasData) return null;
  const final = !lt.running;
  // WP-91103B: cache-write is INCLUSIVE (own + subagent total) and must read
  // consistent with cache_hit_pct; reasoning is a subset of output and is
  // never added on top of it.
  const cacheWriteHit = (lt.hasCacheWrite || lt.hasCacheHit)
    ? html`
      <span class="live-tele-item live-tele-cachew" data-live-cache-write=${lt.cacheWrite}
            data-live-cache-hit=${lt.cacheHit}
            title=${PDC.t('gui.tele.live_cache_title', null,
              'Inclusive cache-write tokens and cache hit rate (own + subagents)')}>
        ${lt.cacheWrite ? PDC.fmtTokens(lt.cacheWrite) + ' '
          + PDC.t('gui.tele.live_cache_write', null, 'c-write') : ''}
        ${lt.cacheHit ? (lt.cacheWrite ? ' \u00B7 ' : '')
          + Math.round(lt.cacheHit) + '% '
          + PDC.t('gui.tele.live_cache_hit', null, 'hit') : ''}
      </span>`
    : null;
  const callsChip = (lt.hasCalls || lt.hasActiveSubs)
    ? html`
      <span class="live-tele-item live-tele-calls" data-live-calls=${lt.calls}
            data-live-active-subagents=${lt.activeSubs}
            title=${PDC.t('gui.tele.live_calls_title', null,
              'Total model calls and active subagents')}>
        ${lt.calls ? PDC.fmtInt(lt.calls) + ' '
          + PDC.t('gui.tele.live_calls', null, 'calls') : ''}
        ${lt.activeSubs ? (lt.calls ? ' \u00B7 ' : '') + lt.activeSubs + ' '
          + PDC.t('gui.tele.live_agents', null, 'agents') : ''}
      </span>`
    : null;
  const ctxChip = (lt.hasCtxPct || lt.hasTokPerSec)
    ? html`
      <span class="live-tele-item live-tele-ctx" data-live-context-pct=${lt.ctxPct}
            data-live-tok-s=${lt.tokPerSec}
            title=${PDC.t('gui.tele.live_ctx_title', null,
              'Context fill and generation speed')}>
        ${lt.ctxPct ? Math.round(lt.ctxPct) + '% '
          + PDC.t('gui.tele.live_ctx', null, 'ctx') : ''}
        ${lt.tokPerSec ? (lt.ctxPct ? ' \u00B7 ' : '') + lt.tokPerSec.toFixed(1) + ' '
          + PDC.t('gui.tele.live_tok_s', null, 'tok/s') : ''}
      </span>`
    : null;
  return html`
    <div class=${'live-tele' + (final ? ' final' : '')} id="liveTelemetryStrip"
         data-live-usage="1" data-live-running=${final ? 'false' : 'true'}
         role="status" aria-live="off"
         title=${PDC.t('gui.tele.live_title', null, 'Live tokens and USD spend for the running execution')}>
      <span class="live-tele-flag">${final
        ? PDC.t('gui.tele.live_final', null, 'Final')
        : PDC.t('gui.tele.live', null, 'LIVE')}</span>
      <span class="live-tele-item" data-live-tokens=${lt.total}
            data-live-fresh-input=${lt.freshInput}
            data-live-cached=${lt.cached}
            data-live-output=${lt.output}
            data-live-reasoning=${lt.reasoning}
            title=${PDC.t('gui.tele.live_tokens_title', null, 'Running input / cached / output tokens')}>
        ${liveTokenText(lt)}
      </span>
      ${cacheWriteHit}
      ${lt.subagentTokens ? html`
        <span class="live-tele-item" data-live-subagent-tokens=${lt.subagentTokens}>
          ${PDC.fmtTokens(lt.subagentTokens)} ${PDC.t('gui.tele.live_agents', null, 'agents')}</span>` : null}
      <span class="live-tele-item" data-live-cost=${lt.shownInclusive.toFixed(4)}>
        ${liveCostText(lt)}
      </span>
      ${lt.hasCap ? html`
        <span class="live-tele-item live-tele-headroom" data-live-headroom=${lt.remaining.toFixed(4)}
              title=${PDC.t('gui.tele.live_headroom_title', null, 'Remaining strict spend cap')}>
          $${lt.remaining.toFixed(4)} ${PDC.t('gui.tele.live_headroom', null, 'cap left')}</span>` : null}
      ${callsChip}
      ${ctxChip}
      ${(lt.turnIn || lt.turnOut || lt.turnCost) ? html`
        <span class="live-tele-item live-tele-turn" data-live-turn="1"
              title=${PDC.t('gui.tele.live_turn_title', null, 'Running turn usage')}>
          ${PDC.t('gui.tele.live_turn', null, 'turn')}
          ${PDC.fmtTokens(lt.turnIn)} ${PDC.t('gui.tele.live_in', null, 'in')} /
          ${PDC.fmtTokens(lt.turnOut)} ${PDC.t('gui.tele.live_out', null, 'out')}${lt.turnCost
            ? ' \u00B7 $' + lt.turnCost.toFixed(4) : ''}
        </span>` : null}
    </div>`;
}

function resolveTerminalStatus(s, prevJob) {
  if (!s || typeof s !== 'object') return 'done';
  const refId = RT.lastJobId || (RT.lastEndedJob && RT.lastEndedJob.id) || 0;
  const ended = (!s.job && RT.lastEndedJob && (!RT.lastEndedJob.id || !refId || RT.lastEndedJob.id === refId))
    ? RT.lastEndedJob : null;
  const raw = String(
    s.terminal_status
    || (ended && ended.terminal_status)
    || (s.last_turn_failure && s.last_turn_failure.terminal_status)
    || ''
  ).trim().toLowerCase();
  if (raw) {
    if (raw === 'canceled' || raw === 'stopped') return 'cancelled';
    if (raw === 'error' || raw === 'budget' || raw === 'budget_exceeded') return 'failed';
    if (raw === 'failed' || raw === 'cancelled' || raw === 'partial' || raw === 'blocked') return raw;
    if (raw === 'done' || raw === 'completed' || raw === 'success' || raw === 'ok') {
      if (!s.error && !s.last_job_error && !(ended && ended.error)
          && !(prevJob && prevJob.cancelled) && !s.cancelled && s.last_job_done !== false) return 'done';
    }
  }
  if ((prevJob && prevJob.cancelled) || s.cancelled) return 'cancelled';
  if (s.error || s.last_job_error || (ended && ended.error)) return 'failed';
  if (s.last_job_done === false) return 'failed';
  return 'done';
}

export {
  LAYOUT_MINS, LiveStreamDrawer, LiveTelemetryStrip, Menu, MenuItem, ShellAlerts, UpdateBanner, WorkspaceBackupsTab, WorkspacePreviewTab,
  liveCostText, liveTelemetryOf, liveTokenText, resolveTerminalStatus, wheelSessionTabs,
  WorkspacePromptTab, addMsg, askHow, buildIndex, captureScrollAnchor,
  collapseDone, composerHeightNow, computeEffectiveLayout, computeVirtualWindow, connect, deliverSteer, dragChat,
  dragComposer, dragRight, dragTerm, ensureIndexVisible, fmtTime,
  getPreferredLayout, handleTablistKeyDown, helpClose,
  helpOpen, helpToggle, isForceStopReady, jobActive, loadBackups, loadFiles,
  loadPreview, loadSnapshot, markPlanGenerating, newThread, openProject, peek,
  pendingSubmitSignature, placeDropdown, planIsComplete, previewSrc, reconcileMessages,
  reconcileTreeRename, refreshLiveAgents, remapTreePath, renameWorkspaceFile,
  resolveAnchoredScrollTop, restoreBackup, retrySteer, runAsTaskFromConfirm, runAutoAnyway,
  scheduleModeCheck, selectThread, sessionPickItems, setAllowSubagents,
  setAutoRoute, setComposerH, setCriticPass, setCriticProfile,
  setPostEditVerify, setPreviewPage,
  setPromptDraft, setReasoningEffort, setView, setWsTab, startNewProject,
  startRun, stepLinearSelection, stop, stopButtonLabel, stopButtonTitle,
  swapTranscript, switchSessionProfile, switchToTaskMode, syncResponsiveLayout, toggleComposer,
  useForceStopReady,
  buildPopoutUrl, GitStatusBar, handleDrawerChord, handleMaxPanelEscape,
  initLayoutSync, initViewState, initVvhSync, openPanelPopout, PanelHeadButtons,
  restorePanelMax, syncAppLayout, toggleDrawer, togglePanelMax,
};
