// pedacito gui view -- Sessions sidebar, lifecycle actions & in-thread search (WP-9011 / WP-9104).
// Native ES module, no build, fully offline. Extracted from app.js to keep
// app.js lean while giving users Open/Resume, Fork, Export, Delete and
// Ctrl+F in-thread search + per-message actions (Edit / Resend / Fork).

import { html } from '../vendor.js';
import { MessageView, inputEl } from './chat.js';
import { securityPreflight } from './dialogs.js';
import { startRun } from './workspace.js';
import { openCutover } from './cutover.js';
import { MODES, PDC, RT, S, currentScope, emit, loadSnapshot, lsGet, lsSet, setView, ssGet, ssSet, switchGuiSession, writeDraft } from '../app.js';

const GUI_DEFAULT_SESSION = 'gui-default';
const SCOPED_DRAFTS_KEY = 'pdc_scoped_drafts_v1';
const SESSION_DRAFTS_KEY = 'pdc_session_drafts';
const SELECTIONS_KEY = 'pdc_scoped_selections_v1';
const MAX_SCOPED_ENTRIES = 60;

function safeJsonMap(raw) {
  if (!raw || typeof raw !== 'string') return {};
  try {
    const parsed = JSON.parse(raw);
    return parsed && typeof parsed === 'object' && !Array.isArray(parsed) ? parsed : {};
  } catch (e) { return {}; }
}

function scopeKey(sc) {
  return JSON.stringify([
    String((sc && sc.workspace) || '__scratchpad__'),
    String((sc && sc.session) || GUI_DEFAULT_SESSION),
    String((sc && sc.thread) || '__default__'),
    String((sc && sc.mode) || 'auto-route'),
  ]);
}

function threadScopeKey(sc) {
  return JSON.stringify([
    String((sc && sc.workspace) || '__scratchpad__'),
    String((sc && sc.session) || GUI_DEFAULT_SESSION),
    String((sc && sc.thread) || '__default__'),
  ]);
}

function pruneScopedMap(map) {
  const keys = Object.keys(map);
  if (keys.length <= MAX_SCOPED_ENTRIES) return map;
  keys.slice(0, keys.length - MAX_SCOPED_ENTRIES).forEach((k) => { delete map[k]; });
  return map;
}

function readScopedDraft(sc) {
  if (!sc) return '';
  const k = scopeKey(sc);
  const sessMap = safeJsonMap(ssGet(SCOPED_DRAFTS_KEY, '{}'));
  if (typeof sessMap[k] === 'string') return sessMap[k];
  const localMap = safeJsonMap(lsGet(SCOPED_DRAFTS_KEY, '{}'));
  return typeof localMap[k] === 'string' ? localMap[k] : '';
}

function writeScopedDraft(sc, text) {
  if (!sc) return;
  const k = scopeKey(sc);
  const val = String(text || '');
  const sessMap = safeJsonMap(ssGet(SCOPED_DRAFTS_KEY, '{}'));
  if (val) sessMap[k] = val; else delete sessMap[k];
  ssSet(SCOPED_DRAFTS_KEY, JSON.stringify(pruneScopedMap(sessMap)));
  const localMap = safeJsonMap(lsGet(SCOPED_DRAFTS_KEY, '{}'));
  if (val) localMap[k] = val; else delete localMap[k];
  lsSet(SCOPED_DRAFTS_KEY, JSON.stringify(pruneScopedMap(localMap)));
}

// Mirror the draft's tab-first, local-fallback storage without persisting
// another copy of the prompt or carrying focus into a new browser tab.
function storeComposerRange(key, range) {
  for (const [get, set] of [[ssGet, ssSet], [lsGet, lsSet]]) {
    const ranges = safeJsonMap(get(SELECTIONS_KEY, '{}'));
    delete ranges[key];
    if (range) ranges[key] = range;
    set(SELECTIONS_KEY, JSON.stringify(pruneScopedMap(ranges)));
  }
}

function clearScopedDraft(sc) {
  if (!sc) return;
  writeScopedDraft(sc, '');
  const key = scopeKey(sc);
  delete RT.scopedEditors[key];
  storeComposerRange(key, null);
}

function rememberComposerSelection(el, scope = currentScope()) {
  if (!el || !RT.identityResolved || el.value !== (S.drafts[scope.mode] || '')) return;
  const key = scopeKey(scope);
  if (!el.value) return;
  const prev = RT.scopedEditors[key];
  const range = { start: el.selectionStart, end: el.selectionEnd,
    direction: el.selectionDirection, length: el.value.length };
  RT.scopedEditors[key] = { ...range, text: el.value, focused: document.activeElement === el };
  pruneScopedMap(RT.scopedEditors);
  if (prev?.text !== el.value || prev.start !== range.start ||
      prev.end !== range.end || prev.direction !== range.direction)
    storeComposerRange(key, range);
}

function restoreComposerEditor(el, restoreFocus = false) {
  if (!el) return;
  const key = scopeKey(currentScope());
  const text = S.drafts[S.mode] || '';
  if (el.value !== text) el.value = text;
  if (!text || el.disabled || !RT.identityResolved) return;
  const saved = RT.scopedEditors[key] || safeJsonMap(ssGet(SELECTIONS_KEY))[key]
    || safeJsonMap(lsGet(SELECTIONS_KEY))[key];
  if (!saved || (saved.text != null && saved.text !== text) || saved.length !== text.length ||
      !Number.isInteger(saved.start) || !Number.isInteger(saved.end) ||
      saved.start < 0 || saved.end < saved.start || saved.end > text.length ||
      !['forward', 'backward', 'none'].includes(saved.direction)) return;
  el.setSelectionRange(saved.start, saved.end, saved.direction);
  if (restoreFocus && saved.focused && document.activeElement === document.body)
    el.focus({ preventScroll: true });
}

function readSessionDrafts() {
  return safeJsonMap(ssGet(SESSION_DRAFTS_KEY, '{}'));
}

function persistSessionDrafts() {
  ssSet(SESSION_DRAFTS_KEY, JSON.stringify(S.sessionDrafts));
}

function closeGuiSession(sid) {
  if (!sid || sid === GUI_DEFAULT_SESSION) return;
  if (sid === S.activeSessionId) switchGuiSession(GUI_DEFAULT_SESSION, { keep: false });
  PDC.api('/api/gui/sessions/close', { session_id: sid }).then((j) => {
    if (!j.ok) { PDC.toast(j.detail || 'Could not close that tab.', true); return; }
    S.guiSessions = j.sessions || S.guiSessions;
    delete S.sessionDrafts[sid];
    delete S.sessionScroll[sid];
    persistSessionDrafts();
    emit();
  });
}

const ATTN_LABELS = { running: 'running', waiting_permission: 'perm', waiting_review: 'review', done: 'done', failed: 'failed', cancelled: 'stopped', partial: 'partial', blocked: 'blocked' };

function attentionBadge(state) {
  const label = ATTN_LABELS[state];
  return label ? html`<span class=${'attn attn-' + state} title=${state}>${label}</span>` : null;
}

function SessionTabItem({ row, active, onSwitch, onClose }) {
  const st = sessionStatusMeta(row.status || row.attention_state);
  const urgentBadge = (row.attention_state === 'waiting_permission' || row.attention_state === 'waiting_review')
    ? attentionBadge(row.attention_state) : null;
  return html`
    <div class=${'sess-tab' + (active ? ' on' : '')}>
      <button class="sess-tab-main" role="tab" aria-selected=${active ? 'true' : 'false'}
              tabIndex=${active ? 0 : -1}
              title=${(row.root || row.title) + ' \u2014 ' + st.label}
              onClick=${() => onSwitch(row.session_id)}>
        <span class=${'sess-status ' + st.cls} title=${st.label} aria-label=${st.label}>${st.glyph}</span>
        ${urgentBadge}
        <span class="sess-tab-title">${row.title || row.session_id}</span>
      </button>
      ${row.session_id !== GUI_DEFAULT_SESSION ? html`
        <button class="sess-tab-close" title=${PDC.t('gui.session.close', null, 'Close tab')}
                aria-label=${PDC.t('gui.session.close', null, 'Close tab')}
                onClick=${() => onClose(row.session_id)}>\u00d7</button>` : null}
    </div>`;
}

const SESSIONS_PAGE_SIZE = 50;
let recentReqSeq = 0;
let searchReqSeq = 0;

function archivedFilter() {
  return String((S.ui && S.ui.sessionArchived) || '0');
}

function loadRecentSessions(opts) {
  const append = !!(opts && opts.append);
  const arch = archivedFilter();
  const prev = Array.isArray(S.ui.sessionRecent) ? S.ui.sessionRecent : [];
  const offset = append ? prev.length : 0;
  const limit = append ? SESSIONS_PAGE_SIZE : Math.max(SESSIONS_PAGE_SIZE, prev.length || SESSIONS_PAGE_SIZE);
  const seq = ++recentReqSeq;
  S.ui.sessionLoading = true;
  S.ui.sessionError = '';
  emit();
  const url = '/api/sessions?archived=' + encodeURIComponent(arch)
    + '&limit=' + limit + '&offset=' + offset;
  return PDC.api(url).then((j) => {
    if (seq !== recentReqSeq || archivedFilter() !== arch) return;
    S.ui.sessionLoading = false;
    if (!j || !j.ok || (j._status && j._status >= 400)) {
      S.ui.sessionError = (j && j.detail) || PDC.t('gui.session.load_error', null,
        PDC.lang === 'es' ? 'No se pudieron cargar las sesiones guardadas.' : 'Could not load saved sessions.');
      emit();
      return;
    }
    const incoming = Array.isArray(j.sessions) ? j.sessions : [];
    if (append) {
      const seen = new Set(prev.map((r) => r.session_id));
      S.ui.sessionRecent = prev.concat(incoming.filter((r) => !seen.has(r.session_id)));
    } else {
      S.ui.sessionRecent = incoming;
    }
    S.ui.sessionTotal = typeof j.total === 'number' ? j.total : S.ui.sessionRecent.length;
    S.ui.sessionHasMore = !!j.has_more;
    S.ui.sessionError = '';
    emit();
  }, () => {
    if (seq !== recentReqSeq || archivedFilter() !== arch) return;
    S.ui.sessionLoading = false;
    S.ui.sessionError = PDC.t('gui.session.load_error', null,
      PDC.lang === 'es' ? 'No se pudieron cargar las sesiones guardadas.' : 'Could not load saved sessions.');
    emit();
  });
}

let sessionSearchTimer = 0;
function runSessionSearch(opts) {
  const append = !!(opts && opts.append);
  const text = (S.ui.sessionQuery || '').trim();
  if (!text) {
    searchReqSeq++;
    S.ui.sessionHits = null;
    S.ui.sessionSearchLoading = false;
    S.ui.sessionSearchError = '';
    S.ui.sessionSearchHasMore = false;
    S.ui.sessionSearchTotal = 0;
    S.ui.sessionSearchOffset = 0;
    emit();
    return Promise.resolve();
  }
  const arch = archivedFilter();
  const prev = append && Array.isArray(S.ui.sessionHits) ? S.ui.sessionHits : [];
  const offset = append ? Number(S.ui.sessionSearchOffset || 0) : 0;
  const limit = SESSIONS_PAGE_SIZE;
  const seq = ++searchReqSeq;
  S.ui.sessionSearchLoading = true;
  S.ui.sessionSearchError = '';
  emit();
  const url = '/api/sessions/search?q=' + encodeURIComponent(text)
    + '&scope=repo&archived=' + encodeURIComponent(arch)
    + '&limit=' + limit + '&offset=' + offset;
  return PDC.api(url).then((j) => {
    if (seq !== searchReqSeq || (S.ui.sessionQuery || '').trim() !== text || archivedFilter() !== arch) return;
    S.ui.sessionSearchLoading = false;
    if (!j || !j.ok || (j._status && j._status >= 400)) {
      S.ui.sessionSearchError = (j && j.detail) || PDC.t('gui.session.search_error', null,
        PDC.lang === 'es' ? 'Error al buscar sesiones.' : 'Could not search saved sessions.');
      emit();
      return;
    }
    const rawHits = Array.isArray(j.hits) ? j.hits : [];
    const seen = new Set(prev.map((h) => h.session_id));
    const fresh = [];
    rawHits.forEach((hit) => {
      if (seen.has(hit.session_id)) return;
      seen.add(hit.session_id);
      fresh.push(hit);
    });
    S.ui.sessionHits = prev.concat(fresh);
    S.ui.sessionSearchOffset = offset + rawHits.length;
    S.ui.sessionSearchHasMore = !!j.has_more;
    S.ui.sessionSearchTotal = typeof j.total === 'number' ? j.total : S.ui.sessionHits.length;
    S.ui.sessionSearchError = '';
    emit();
  }, () => {
    if (seq !== searchReqSeq || (S.ui.sessionQuery || '').trim() !== text || archivedFilter() !== arch) return;
    S.ui.sessionSearchLoading = false;
    S.ui.sessionSearchError = PDC.t('gui.session.search_error', null,
      PDC.lang === 'es' ? 'Error al buscar sesiones.' : 'Could not search saved sessions.');
    emit();
  });
}

function setSessionQuery(q) {
  S.ui.sessionQuery = q;
  clearTimeout(sessionSearchTimer);
  sessionSearchTimer = setTimeout(() => runSessionSearch(), 220);
  emit();
}

function setArchivedFilter(mode) {
  const next = mode === 'only' || mode === '1' ? mode : '0';
  if (archivedFilter() === next) return;
  S.ui.sessionArchived = next;
  S.ui.sessionRecent = [];
  S.ui.sessionHasMore = false;
  S.ui.sessionHits = null;
  S.ui.sessionSearchHasMore = false;
  S.ui.sessionSearchOffset = 0;
  emit();
  loadRecentSessions();
  if ((S.ui.sessionQuery || '').trim()) runSessionSearch();
}

function toggleSessionsSidebar() {
  S.ui.sessionsOpen = !S.ui.sessionsOpen;
  if (S.ui.sessionsOpen) loadRecentSessions();
  emit();
}

function sessionAction(kind, row) {
  const send = (body) => {
    PDC.api('/api/sessions/' + encodeURIComponent(row.session_id) + '/' + kind, body).then((j) => {
      if (!j || !j.ok) { PDC.toast((j && j.detail) || 'Could not update that session.', true); return; }
      loadRecentSessions();
      if ((S.ui.sessionQuery || '').trim()) runSessionSearch();
    }, () => PDC.toast('Could not update that session.', true));
  };
  if (kind === 'pin') { send({ pinned: !row.pinned }); return; }
  if (kind === 'archive') { send({ archived: !row.archived }); return; }
  PDC.prompt(PDC.t('gui.session.rename_prompt', null, 'Rename session'), row.title || '').then((title) => {
    if (!title || !title.trim()) return;
    send({ title: title.trim() });
  });
}

// F-02: full session lifecycle -- Open / Resume, Fork, Export, Delete.
function sessionOpen(row) {
  PDC.api('/api/sessions/' + encodeURIComponent(row.session_id) + '/open', {}).then((j) => {
    if (!j || !j.ok) { PDC.toast((j && j.detail) || 'Could not open that session.', true); return; }
    PDC.toast('Session opened (' + (j.turns || 0) + ' turns).');
    loadSnapshot();
  }, () => PDC.toast('Could not open that session.', true));
}

function forkSessionReason(row) {
  const s = S.status || {};
  if (!s.root) {
    return PDC.t('gui.session.fork_no_project', null,
      PDC.lang === 'es' ? 'Abre un proyecto para bifurcar sesiones.' : 'Open a project to fork sessions.');
  }
  if (s.job && s.active_thread_store_id && row && row.session_id === s.active_thread_store_id) {
    return PDC.t('gui.session.fork_busy', null,
      PDC.lang === 'es' ? 'Det\u00e9n la ejecuci\u00f3n actual antes de bifurcar.' : 'Stop the running job before forking.');
  }
  return '';
}

function sessionFork(row) {
  const reason = forkSessionReason(row);
  if (reason) { PDC.toast(reason, true); return; }
  PDC.prompt(PDC.t('gui.session.fork_prompt', null, 'Fork branch name'), 'fork-' + Date.now()).then((branch) => {
    if (!branch || !branch.trim()) return;
    const isActive = !!(S.status && S.status.active_thread_store_id === row.session_id);
    PDC.api('/api/sessions/' + encodeURIComponent(row.session_id) + '/fork',
      { branch: branch.trim(), open: isActive }).then((j) => {
      if (!j || !j.ok) { PDC.toast((j && j.detail) || 'Could not fork that session.', true); return; }
      loadRecentSessions();
      if (j.reopened || isActive) loadSnapshot();
    }, () => PDC.toast('Could not fork that session.', true));
  });
}

function sessionDelete(row) {
  const msg = PDC.t('gui.session.delete_prompt', null,
    PDC.lang === 'es'
      ? '\u00bfEliminar esta sesi\u00f3n guardada y su historial vinculado? Esto no se puede deshacer (cerrar una pesta\u00f1a solo quita la vista).'
      : 'Delete this saved session and its linked conversation history? This cannot be undone (closing a tab only removes its view).');
  const okLabel = PDC.t('gui.session.delete', null, 'Delete');
  PDC.confirm(msg, okLabel, true).then((ok) => {
    if (!ok) return;
    const wasActive = !!(S.status && S.status.active_thread_store_id === row.session_id);
    PDC.api('/api/sessions/' + encodeURIComponent(row.session_id) + '/delete', {}).then((j) => {
      if (!j || !j.ok) { PDC.toast((j && j.detail) || 'Could not delete that session.', true); return; }
      loadRecentSessions();
      if ((S.ui.sessionQuery || '').trim()) runSessionSearch();
      if (wasActive || (j.removed_threads && j.removed_threads.length)) loadSnapshot();
    }, () => PDC.toast('Could not delete that session.', true));
  });
}

function sessionExport(row, format) {
  PDC.api('/api/sessions/' + encodeURIComponent(row.session_id) + '/export?format=' + (format || 'md'))
    .then((j) => {
      if (!j || !j.ok) { PDC.toast((j && j.detail) || 'Could not export that session.', true); return; }
      const blob = new Blob([j.content || ''], { type: format === 'json' ? 'application/json' : 'text/markdown' });
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = j.filename || ('session-' + row.session_id + '.' + (format || 'md'));
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 5000);
    }, () => PDC.toast('Could not export that session.', true));
}

// ---- in-thread search + per-message actions (F-02 / WP-9104) ---------------
function messageSearchText(m) {
  return (String(m.text || '') + ' ' + String(m.head || '') + ' '
    + String(m.role || '') + ' ' + String(m.kind || '')).toLowerCase();
}

function matchesSearch(m) {
  const q = (S.search.q || '').trim().toLowerCase();
  if (!q) return true;
  return messageSearchText(m).indexOf(q) >= 0;
}

function currentComposerDraft() {
  if (inputEl && typeof inputEl.value === 'string') return inputEl.value;
  return String((S.drafts && S.drafts[S.mode]) || '');
}

function applyCopyToComposer(text) {
  S.drafts[S.mode] = text;
  writeDraft(text);
  if (inputEl) { inputEl.value = text; inputEl.focus(); }
  S.search.q = '';
  setView('chat');
  emit();
}

function editMessage(m) {
  if (!m) return;
  const text = String(m.text || '');
  const curDraft = currentComposerDraft();
  if (curDraft.trim() && curDraft !== text) {
    const msg = PDC.t('gui.msg.replace_draft_confirm', null,
      PDC.lang === 'es'
        ? 'Tienes texto sin enviar en el compositor. \u00bfReemplazarlo con una copia de este mensaje para editar?'
        : 'You have unsent text in the composer. Replace it with a copy of this message for editing?');
    const okLabel = PDC.t('gui.msg.replace_draft_ok', null,
      PDC.lang === 'es' ? 'Reemplazar borrador' : 'Replace draft');
    PDC.confirm(msg, okLabel, false).then((ok) => {
      if (ok) applyCopyToComposer(text);
    });
    return;
  }
  applyCopyToComposer(text);
}

async function resendMessage(m) {
  if (!m || String(m.role || '').toLowerCase() !== 'user') return;
  const text = String(m.text || '').trim();
  if (!text) return;
  const s = S.status || {};
  if (s.job) {
    PDC.toast(PDC.t('gui.msg.resend_busy', null,
      PDC.lang === 'es' ? 'Espera a que termine la ejecuci\u00f3n actual antes de reenviar.' : 'Wait for the current run to finish before resending.'), true);
    return;
  }
  const modeKey = (m.mode && MODES[m.mode]) ? m.mode : (MODES[S.mode] ? S.mode : 'auto-route');
  const needsProject = modeKey !== 'new' && modeKey !== 'explain' && modeKey !== 'how';
  if (needsProject && !s.root) { PDC.toast('Open a project first.', true); return; }
  const apiMode = (MODES[modeKey] && MODES[modeKey].api) || 'auto-route';
  const body = {
    mode: apiMode,
    prompt: text,
    text: text,
    attachments: [],
    profile: (S.ui && S.ui.pendingProfile !== null && S.ui.pendingProfile !== undefined)
      ? S.ui.pendingProfile
      : (s.profile || ''),
  };
  let pre = { send: true, choice: null };
  try {
    pre = await securityPreflight(body);
  } catch (e) {
    return;
  }
  if (!pre || !pre.send) return;
  if (pre.choice === 'ack') body.acknowledge_secrets = true;
  else if (pre.choice === 'redact') body.redact_secrets = true;
  S.search.q = '';
  setView('chat');
  startRun(body, '/api/chat');
}

function forkUnavailableReason(m) {
  if (!m) {
    return PDC.t('gui.msg.fork_unavailable', null,
      PDC.lang === 'es' ? 'No hay mensaje para bifurcar.' : 'No message selected to fork.');
  }
  const s = S.status || {};
  if (s.job) {
    return PDC.t('gui.msg.fork_busy', null,
      PDC.lang === 'es' ? 'Det\u00e9n la ejecuci\u00f3n actual antes de bifurcar.' : 'Stop the running job before forking.');
  }
  if (!s.root) {
    return PDC.t('gui.msg.fork_no_project', null,
      PDC.lang === 'es' ? 'Abre un proyecto para bifurcar turnos guardados.' : 'Open a project to fork saved turns.');
  }
  const sid = m.session_store_id || s.active_thread_store_id || '';
  if (!sid) {
    return PDC.t('gui.msg.fork_no_session', null,
      PDC.lang === 'es' ? 'Esta conversaci\u00f3n a\u00fan no tiene una sesi\u00f3n guardada.' : 'This conversation does not have a saved session yet.');
  }
  const role = String(m.role || '').toLowerCase();
  if (role !== 'user' && role !== 'assistant') {
    return PDC.t('gui.msg.fork_role', null,
      PDC.lang === 'es' ? 'Solo se pueden bifurcar turnos de usuario o asistente.' : 'Only saved user or assistant turns can be forked.');
  }
  if (!m.turn_id) {
    return PDC.t('gui.msg.fork_no_turn', null,
      PDC.lang === 'es' ? 'Este mensaje a\u00fan no tiene un ID de turno guardado.' : 'This message does not have a saved turn ID yet.');
  }
  return '';
}

function forkFromMessage(m) {
  const reason = forkUnavailableReason(m);
  if (reason) {
    PDC.toast(reason, true);
    return;
  }
  const s = S.status || {};
  const sid = m.session_store_id || s.active_thread_store_id;
  PDC.api('/api/sessions/' + encodeURIComponent(sid) + '/fork',
    { branch: 'fork-' + Date.now(), from_turn: m.turn_id, open: true }).then((j) => {
    if (!j || !j.ok) { PDC.toast((j && j.detail) || 'Could not fork from here.', true); return; }
    loadRecentSessions();
    loadSnapshot();
    S.search.q = '';
    setView('chat');
    PDC.toast(PDC.t('gui.msg.forked', null,
      PDC.lang === 'es' ? 'Bifurcado desde este turno.' : 'Forked from this turn.'));
  }, () => PDC.toast('Could not fork from here.', true));
}

function SearchMessageList() {
  const msgs = S.msgs.filter(matchesSearch);
  const busy = !!(S.status && S.status.job);
  return html`
    <div id="messages" class="searching">
      ${!msgs.length ? html`<div class="muted small-text" style="padding:12px">
        ${PDC.t('gui.search.none', null, 'No messages match your search.')}</div>` : null}
      ${msgs.map((m) => {
        const isUser = String(m.role || '').toLowerCase() === 'user';
        const forkReason = forkUnavailableReason(m);
        return html`
          <div key=${m.id} class="search-hit">
            <${MessageView} m=${m} />
            <div class="msg-actions">
              <button class="ghost small msg-edit-btn" title=${PDC.t('gui.msg.edit_copy_title', null,
                PDC.lang === 'es' ? 'Editar una copia en el compositor' : 'Edit a copy in the composer')}
                      onClick=${() => editMessage(m)}>${PDC.t('gui.msg.edit', null, 'Edit')}</button>
              ${isUser ? html`
                <button class="ghost small msg-resend-btn" disabled=${busy}
                        title=${busy
                          ? PDC.t('gui.msg.resend_busy', null, 'Wait for the current run to finish before resending.')
                          : PDC.t('gui.msg.resend', null, 'Resend this prompt')}
                        onClick=${() => resendMessage(m)}>${PDC.t('gui.msg.resend', null, 'Resend')}</button>` : null}
              <button class="ghost small msg-fork-btn"
                      disabled=${!!forkReason}
                      data-fork-reason=${forkReason || ''}
                      title=${forkReason || PDC.t('gui.msg.fork', null, 'Fork from here')}
                      onClick=${() => forkFromMessage(m)}>${PDC.t('gui.msg.fork', null, 'Fork from here')}</button>
            </div>
          </div>`;
      })}
    </div>`;
}

function isSubagentsExpanded(parentId) {
  return !!(S.ui && S.ui.expandedSubagents && S.ui.expandedSubagents[parentId]);
}

function toggleSubagentsExpanded(parentId) {
  if (!S.ui || !parentId) return;
  if (!S.ui.expandedSubagents) S.ui.expandedSubagents = {};
  S.ui.expandedSubagents[parentId] = !S.ui.expandedSubagents[parentId];
  emit();
}

function formatSessionTime(ts) {
  const n = Number(ts);
  if (!Number.isFinite(n) || n <= 0) return '';
  const d = new Date(n * 1000);
  if (Number.isNaN(d.getTime())) return '';
  const pad = (v) => (v < 10 ? '0' + v : String(v));
  return pad(d.getMonth() + 1) + '/' + pad(d.getDate())
    + ' ' + pad(d.getHours()) + ':' + pad(d.getMinutes());
}

function sessionStatusMeta(status) {
  let s = String(status || '').trim().toLowerCase();
  if (s === 'cancelled' || s === 'canceled') s = 'stopped';
  else if (s === 'error') s = 'failed';
  else if (s === 'complete' || s === 'completed' || s === 'success') s = 'done';
  switch (s) {
    case 'running':
      return {
        glyph: '\u25cf',
        cls: 'st-running',
        label: PDC.t('gui.session.status_running', null, 'Running'),
      };
    case 'waiting_subagent':
      return {
        glyph: '\u21c4',
        cls: 'st-waiting_subagent',
        label: PDC.t('gui.session.status_waiting_subagent', null, 'Waiting for subagent'),
      };
    case 'waiting_permission':
      return {
        glyph: '\u23f8',
        cls: 'st-waiting',
        label: PDC.t('gui.session.status_waiting_permission', null, 'Waiting for permission'),
      };
    case 'waiting_review':
      return {
        glyph: '\u23f8',
        cls: 'st-waiting',
        label: PDC.t('gui.session.status_waiting_review', null, 'Waiting for review'),
      };
    case 'paused_rate_limit':
      return {
        glyph: '\u23f8',
        cls: 'st-waiting',
        label: PDC.t('gui.session.status_paused_rate_limit', null, 'Paused (rate limit cooldown)'),
      };
    case 'done':
      return {
        glyph: '\u2713',
        cls: 'st-done',
        label: PDC.t('gui.session.status_done', null, 'Complete'),
      };
    case 'stopped':
      return {
        glyph: '\u25a0',
        cls: 'st-stopped',
        label: PDC.t('gui.session.status_stopped', null, 'Stopped'),
      };
    case 'failed':
      return {
        glyph: '\u2715',
        cls: 'st-failed',
        label: PDC.t('gui.session.status_failed', null, 'Failed'),
      };
    default:
      return {
        glyph: '\u25cb',
        cls: 'st-idle',
        label: PDC.t('gui.session.status_idle', null, 'Idle'),
      };
  }
}

function groupSessionRows(rows) {
  const list = Array.isArray(rows) ? rows : [];
  const parentIds = new Set();
  list.forEach((r) => {
    if (r && r.session_id && !r.is_subagent) parentIds.add(r.session_id);
  });
  const childrenByParent = new Map();
  const topRows = [];
  list.forEach((r) => {
    if (!r) return;
    if (r.is_subagent && r.parent_session_id && parentIds.has(r.parent_session_id)) {
      let arr = childrenByParent.get(r.parent_session_id);
      if (!arr) { arr = []; childrenByParent.set(r.parent_session_id, arr); }
      arr.push(r);
    } else {
      topRows.push(r);
    }
  });
  childrenByParent.forEach((arr) => {
    arr.sort((a, b) => {
      const sa = Number(a.subagent_seq || 0);
      const sb = Number(b.subagent_seq || 0);
      if (sa > 0 && sb > 0 && sa !== sb) return sa - sb;
      return Number(a.created_at || a.updated_at || 0)
        - Number(b.created_at || b.updated_at || 0);
    });
  });
  return { topRows, childrenByParent };
}

function renderSubagentRow(row, isOrphan) {
  const tsLabel = formatSessionTime(row.updated_at || row.created_at);
  const st = sessionStatusMeta(row.status);
  return html`
    <div key=${row.session_id}
         class=${'sess-row is-subagent' + (isOrphan ? ' is-orphan' : '') + (row.archived ? ' archived' : '')}>
      <div class="sess-row-main" role="button" tabindex="0"
           title=${PDC.t('gui.session.open_title', null, 'Open this session in the chat')}
           onClick=${() => sessionOpen(row)}
           onKeyDown=${(e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); sessionOpen(row); } }}>
        <div class="sess-row-title">
          <span class=${'sess-status ' + st.cls} title=${st.label} aria-label=${st.label}>${st.glyph}</span>
          <span class="sess-pill sess-pill-sub">${PDC.t('gui.session.subagent_pill', null, 'subagent')}</span>
          ${row.subagent_role ? html`<span class="sess-pill sess-pill-role">${row.subagent_role}</span>` : null}
          ${row.subagent_model ? html`<span class="sess-pill sess-pill-model">${row.subagent_model}</span>` : null}
          ${row.archived ? html`<span class="sess-pill">${PDC.t('gui.session.archived_pill', null, 'archived')}</span>` : null}
          <span class="sess-row-name">${row.title || row.session_id}</span>
          ${tsLabel ? html`<span class="sess-time">${tsLabel}</span>` : null}
        </div>
        ${row.snippet ? html`<div class="sess-snippet">${row.snippet}</div>` : null}
      </div>
      <div class="sess-row-actions">
        <button class="ghost small" onClick=${() => sessionOpen(row)}>${PDC.t('gui.session.open', null, 'Open')}</button>
        <button class="ghost small" onClick=${() => sessionExport(row, 'md')}>${PDC.t('gui.session.export', null, 'Export')}</button>
        <button class="ghost small danger" onClick=${() => sessionDelete(row)}>${PDC.t('gui.session.delete', null, 'Delete')}</button>
      </div>
    </div>`;
}

function SessionsSidebar() {
  const query = S.ui.sessionQuery || '';
  const searching = !!query.trim();
  const arch = archivedFilter();
  const rows = searching ? (S.ui.sessionHits || []) : (S.ui.sessionRecent || []);
  const { topRows, childrenByParent } = groupSessionRows(rows);
  const loading = searching ? !!S.ui.sessionSearchLoading : !!S.ui.sessionLoading;
  const err = searching ? (S.ui.sessionSearchError || '') : (S.ui.sessionError || '');
  const hasMore = searching ? !!S.ui.sessionSearchHasMore : !!S.ui.sessionHasMore;
  const total = searching ? Number(S.ui.sessionSearchTotal || rows.length) : Number(S.ui.sessionTotal || rows.length);
  const emptyText = searching
    ? PDC.t('gui.session.no_hits', null, 'No matching sessions.')
    : arch === 'only'
      ? PDC.t('gui.session.no_archived', null, PDC.lang === 'es' ? 'No hay sesiones archivadas.' : 'No archived sessions.')
      : PDC.t('gui.session.none', null, 'No saved sessions yet.');
  const filterBtn = (val, label) => html`
    <button type="button"
            class=${'ghost small' + (arch === val ? ' primary' : '')}
            aria-pressed=${arch === val ? 'true' : 'false'}
            data-archived-filter=${val}
            onClick=${() => setArchivedFilter(val)}>${label}</button>`;
  return html`
    <div class="sess-side" id="sessionSide">
      <div class="row" style="gap:6px;flex-wrap:wrap">
        <input type="search" class="sess-search grow" id="sessionSearch" value=${query}
               placeholder=${PDC.t('gui.session.search', null, 'Search saved sessions')}
               oninput=${(e) => setSessionQuery(e.target.value)} />
        <div class="row" id="sessionArchivedFilter" role="group" aria-label=${PDC.t('gui.session.filter_label', null, 'Session filter')} style="gap:4px">
          ${filterBtn('0', PDC.t('gui.session.filter_active', null, PDC.lang === 'es' ? 'Activas' : 'Active'))}
          ${filterBtn('only', PDC.t('gui.session.filter_archived', null, PDC.lang === 'es' ? 'Archivadas' : 'Archived'))}
          ${filterBtn('1', PDC.t('gui.session.filter_all', null, PDC.lang === 'es' ? 'Todas' : 'All'))}
        </div>
        <button type="button" class="ghost small" id="cutoverOpen"
                onClick=${() => openCutover()}>${PDC.t('gui.cutover.open', null, 'Cutover')}</button>
      </div>
      <div class="sess-list">
        ${loading && !rows.length ? html`<div class="muted small-text" id="sessionLoading">${
          PDC.t('gui.session.loading', null, PDC.lang === 'es' ? 'Cargando sesiones\u2026' : 'Loading sessions\u2026')
        }</div>` : null}
        ${err ? html`
          <div class="note-box err small-text row" id="sessionError" style="gap:8px;align-items:center">
            <span class="grow">${err}</span>
            <button class="small" id="sessionRetryBtn"
                    onClick=${() => (searching ? runSessionSearch() : loadRecentSessions())}>${
              PDC.t('gui.retry', null, PDC.lang === 'es' ? 'Reintentar' : 'Retry')
            }</button>
          </div>` : null}
        ${!loading && !err && !rows.length ? html`<div class="muted small-text" id="sessionEmpty">${emptyText}</div>` : null}
        ${topRows.map((row) => {
          if (row.is_subagent) return renderSubagentRow(row, true);
          const forkReason = forkSessionReason(row);
          const children = childrenByParent.get(row.session_id) || [];
          const expanded = children.length > 0 && isSubagentsExpanded(row.session_id);
          const tsLabel = formatSessionTime(row.updated_at || row.created_at);
          const st = sessionStatusMeta(row.status);
          const parentRow = html`
            <div key=${row.session_id} class=${'sess-row' + (row.archived ? ' archived' : '')}>
              <div class="sess-row-main" role="button" tabindex="0"
                   title=${PDC.t('gui.session.open_title', null, 'Open this session in the chat')}
                   onClick=${() => sessionOpen(row)}
                   onKeyDown=${(e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); sessionOpen(row); } }}>
                <div class="sess-row-title">
                  <span class=${'sess-status ' + st.cls} title=${st.label} aria-label=${st.label}>${st.glyph}</span>
                  ${row.pinned ? html`<span class="sess-pill">pinned</span>` : null}
                  ${row.archived ? html`<span class="sess-pill">${PDC.t('gui.session.archived_pill', null, 'archived')}</span>` : null}
                  <span class="sess-row-name">${row.title || row.session_id}</span>
                  ${row.git_branch ? html`<span class="sess-pill">${row.git_branch}</span>` : null}
                  ${tsLabel ? html`<span class="sess-time">${tsLabel}</span>` : null}
                </div>
                ${row.snippet ? html`<div class="sess-snippet">${row.snippet}</div>` : null}
              </div>
              <div class="sess-row-actions">
                <button class="ghost small" onClick=${() => sessionOpen(row)}>${PDC.t('gui.session.open', null, 'Open')}</button>
                <button class="ghost small" disabled=${!!forkReason} title=${forkReason || PDC.t('gui.session.fork', null, 'Fork')}
                        onClick=${() => sessionFork(row)}>${PDC.t('gui.session.fork', null, 'Fork')}</button>
                <button class="ghost small" onClick=${() => sessionExport(row, 'md')}>${PDC.t('gui.session.export', null, 'Export')}</button>
                <button class="ghost small" onClick=${() => sessionAction('pin', row)}>${row.pinned ? 'Unpin' : 'Pin'}</button>
                <button class="ghost small" onClick=${() => sessionAction('rename', row)}>Rename</button>
                <button class="ghost small" onClick=${() => sessionAction('archive', row)}>${row.archived ? 'Unarchive' : 'Archive'}</button>
                <button class="ghost small danger" onClick=${() => sessionDelete(row)}>${PDC.t('gui.session.delete', null, 'Delete')}</button>
              </div>
            </div>`;
          if (!children.length) return parentRow;
          return html`
            <div key=${row.session_id} class="sess-group">
              ${parentRow}
              <div class="sess-sub-bar">
                <button type="button"
                        class="ghost small sess-sub-toggle"
                        aria-expanded=${expanded ? 'true' : 'false'}
                        data-parent-id=${row.session_id}
                        onClick=${() => toggleSubagentsExpanded(row.session_id)}>
                  ${'\u21b3 ' + PDC.t('gui.session.subagents_count', { count: children.length },
                    children.length === 1 ? '1 subagent' : (children.length + ' subagents'))}
                </button>
              </div>
              ${expanded ? html`
                <div class="sess-children" data-parent-id=${row.session_id}>
                  ${children.map((c) => renderSubagentRow(c, false))}
                </div>` : null}
            </div>`;
        })}
        ${hasMore ? html`
          <div class="row" style="justify-content:center;padding-top:4px">
            <button class="ghost small" id="sessionLoadMore" disabled=${loading}
                    onClick=${() => (searching ? runSessionSearch({ append: true }) : loadRecentSessions({ append: true }))}>${
              loading
                ? PDC.t('gui.session.loading', null, PDC.lang === 'es' ? 'Cargando\u2026' : 'Loading\u2026')
                : PDC.t('gui.session.load_more', { shown: rows.length, total: total },
                    (PDC.lang === 'es' ? 'Cargar m\u00e1s' : 'Load more') + ' (' + rows.length + '/' + total + ')')
            }</button>
          </div>` : null}
      </div>
    </div>`;
}

export { ATTN_LABELS, SearchMessageList, SessionTabItem, SessionsSidebar, attentionBadge, clearScopedDraft, closeGuiSession, loadRecentSessions, persistSessionDrafts, pruneScopedMap, readScopedDraft, readSessionDrafts, rememberComposerSelection, restoreComposerEditor, safeJsonMap, scopeKey, sessionStatusMeta, threadScopeKey, toggleSessionsSidebar, writeScopedDraft };
