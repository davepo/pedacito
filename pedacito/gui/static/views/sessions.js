// pedacito gui view -- Sessions sidebar, lifecycle actions & in-thread search (WP-9011 / WP-9104).
// Native ES module, no build, fully offline. Extracted from app.js to keep
// app.js lean while giving users Open/Resume, Fork, Export, Delete and
// Ctrl+F in-thread search + per-message actions (Edit / Resend / Fork).

import { html } from '../vendor.js';
import { MessageView, inputEl } from './chat.js';
import { securityPreflight } from './dialogs.js';
import { startRun, openProject } from './workspace.js';
import { openCheckpointsDialog } from './review.js';
import { openCutover } from './cutover.js';
import { GUI_TABS_REORDER_API, MODES, PDC, RT, S, TAB_ORDER_KEY, currentScope, emit, loadSnapshot, lsGet, lsSet, setView, ssGet, ssSet, switchGuiSession, writeDraft } from '../app.js';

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
  const valueChanged = el.value !== text;
  if (valueChanged) el.value = text;
  if (!text || el.disabled || !RT.identityResolved) return;
  if (!valueChanged && document.activeElement === el) {
    // The live editor already owns focus: keep the user's current caret and
    // selection (and persist it) instead of clobbering it with a stale range.
    rememberComposerSelection(el);
    return;
  }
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

// ---- WP-91103A Slice 4B: GUI tab reorder (drag, arrow buttons, Alt+Arrows) ----
function sortRowsByOrder(list, order) {
  const rank = new Map((order || []).map((id, i) => [id, i]));
  const end = (order || []).length;
  return (Array.isArray(list) ? list : []).slice().sort((a, b) => {
    const ra = rank.get(String(a.session_id));
    const rb = rank.get(String(b.session_id));
    return (ra === undefined ? end : ra) - (rb === undefined ? end : rb);
  });
}

function applyTabOrder(rows) {
  const raw = Array.isArray(rows) ? rows : [];
  if (!raw.length) return Array.isArray(S.guiSessions) ? S.guiSessions : [];
  if (raw.every((r) => typeof r === 'string')) {
    const current = Array.isArray(S.guiSessions) ? S.guiSessions.slice() : [];
    const currentIds = current.map((r) => String(r.session_id));
    const order = [];
    const seen = new Set();
    raw.forEach((id) => {
      const k = String(id || '');
      if (!k || seen.has(k)) return;
      seen.add(k);
      order.push(k);
    });
    currentIds.forEach((id) => {
      if (!seen.has(id)) { seen.add(id); order.push(id); }
    });
    S.tabOrder = order;
    lsSet(TAB_ORDER_KEY, JSON.stringify(order));
    S.guiSessions = sortRowsByOrder(current, order);
    return S.guiSessions;
  }
  const list = raw.filter((r) => r && typeof r === 'object' && r.session_id);
  if (!list.length) return Array.isArray(S.guiSessions) ? S.guiSessions : [];
  const ids = list.map((r) => String(r.session_id));
  const known = new Set(ids);
  const order = [];
  const seen = new Set();
  (Array.isArray(S.tabOrder) ? S.tabOrder : []).forEach((id) => {
    const k = String(id || '');
    if (!k || seen.has(k) || !known.has(k)) return;
    seen.add(k);
    order.push(k);
  });
  ids.forEach((id) => { if (!seen.has(id)) { seen.add(id); order.push(id); } });
  S.tabOrder = order;
  lsSet(TAB_ORDER_KEY, JSON.stringify(order));
  S.guiSessions = sortRowsByOrder(list, order);
  return S.guiSessions;
}

function reorderGuiTabs(order) {
  const wanted = (Array.isArray(order) ? order : [])
    .map((id) => String(id || '')).filter(Boolean);
  if (!wanted.length) return;
  const prevOrder = Array.isArray(S.tabOrder) ? S.tabOrder.slice() : [];
  const prevRows = Array.isArray(S.guiSessions) ? S.guiSessions.slice() : [];
  applyTabOrder(wanted);
  emit();
  PDC.api(GUI_TABS_REORDER_API, { order: S.tabOrder.slice() }).then((j) => {
    if (j && j.ok) {
      if (Array.isArray(j.tab_order)) applyTabOrder(j.tab_order);
      else if (Array.isArray(j.sessions)) applyTabOrder(j.sessions);
      emit();
      return;
    }
    S.tabOrder = prevOrder;
    S.guiSessions = prevRows;
    emit();
    PDC.toast((j && j.detail) || 'Could not save the new tab order.', true);
  }, () => {
    S.tabOrder = prevOrder;
    S.guiSessions = prevRows;
    emit();
    PDC.toast('Could not save the new tab order.', true);
  });
}

function guiTabCount() {
  return Array.isArray(S.guiSessions) ? S.guiSessions.length : 0;
}

function guiTabIds() {
  return (Array.isArray(S.guiSessions) ? S.guiSessions : [])
    .map((r) => String((r && r.session_id) || '')).filter(Boolean);
}

function tabOrderAfterMove(sid, delta) {
  const ids = guiTabIds();
  const from = ids.indexOf(String(sid || ''));
  const to = from + Number(delta || 0);
  if (from < 0 || to < 0 || to >= ids.length) return null;
  const next = ids.slice();
  next.splice(from, 1);
  next.splice(to, 0, String(sid));
  return next;
}

function tabOrderAfterDrop(fromSid, toSid) {
  const from = String(fromSid || '');
  const to = String(toSid || '');
  if (!from || !to || from === to) return null;
  const ids = guiTabIds();
  const at = ids.indexOf(to);
  if (at < 0) return null;
  const without = ids.filter((id) => id !== from);
  const insertAt = Math.max(0, Math.min(without.indexOf(to), without.length));
  without.splice(insertAt, 0, from);
  return without;
}

function moveGuiTab(sid, delta) {
  const order = tabOrderAfterMove(sid, delta);
  if (!order) return;
  reorderGuiTabs(order);
}

function dropGuiTab(fromSid, toSid) {
  const order = tabOrderAfterDrop(fromSid, toSid);
  if (!order) return;
  reorderGuiTabs(order);
}

function clearTabDrag() {
  if (!S.ui) return;
  S.ui.dragGuiTab = '';
  S.ui.dragOverGuiTab = '';
}

function closeGuiSession(sid) {
  sid = String(sid || '');
  if (!sid) return;
  // WP-91103A Slice 4B: every tab is closable -- the server decides whether to
  // answer a fresh replacement tab (`replace: true`), so POST first and adopt
  // the server truth before moving if we closed the active tab.
  const wasActive = sid === (S.activeSessionId || GUI_DEFAULT_SESSION);
  PDC.api('/api/gui/sessions/close', { session_id: sid, replace: true }).then((j) => {
    if (!j || !j.ok) { PDC.toast((j && j.detail) || 'Could not close that tab.', true); return; }
    if (Array.isArray(j.tab_order)) applyTabOrder(j.tab_order);
    S.guiSessions = Array.isArray(j.sessions) ? j.sessions : S.guiSessions;
    applyTabOrder(S.guiSessions);
    delete S.sessionDrafts[sid];
    delete S.sessionScroll[sid];
    persistSessionDrafts();
    if (wasActive) {
      const rows = Array.isArray(S.guiSessions) ? S.guiSessions : [];
      const next = String(j.fresh_session_id || j.active_session_id
        || (rows[0] && rows[0].session_id) || GUI_DEFAULT_SESSION);
      if (j.fresh_session_id) {
        PDC.toast(PDC.t('gui.session.fresh_tab', null, 'Fresh tab opened.'));
      }
      // WP-91103B Defect 1: closing the LAST tab reseeds the SAME default
      // tab id server-side. The plain switch no-ops for the same id, which
      // used to leave the just-closed conversation on screen with an SSE
      // stream bound to the replaced state's bus (frozen UI). `force` runs
      // the full switch (fresh snapshot + SSE reconnect) even for the same
      // id, and `keep: false` drops the closed tab's draft/scroll state.
      switchGuiSession(next, { keep: false, force: next === (S.activeSessionId || GUI_DEFAULT_SESSION) });
    }
    emit();
  });
}

const ATTN_LABELS = { running: 'running', waiting_permission: 'perm', waiting_review: 'review', done: 'done', failed: 'failed', cancelled: 'stopped', partial: 'partial', blocked: 'blocked' };

function attentionBadge(state) {
  const label = ATTN_LABELS[state];
  return label ? html`<span class=${'attn attn-' + state} title=${state}>${label}</span>` : null;
}

function SessionTabItem({ row, active, index, count, onSwitch, onClose }) {
  ensureOrgState();
  const st = sessionStatusMeta(row.status || row.attention_state);
  const urgentBadge = (row.attention_state === 'waiting_permission' || row.attention_state === 'waiting_review')
    ? attentionBadge(row.attention_state) : null;
  const sid = row.session_id;
  const renaming = S.ui.renamingGuiTab === sid;
  const total = Math.max(1, Number(count) || guiTabCount() || 1);
  const idx = Math.max(0, Math.min(Number(index) || 0, total - 1));
  const dragging = S.ui.dragGuiTab === sid;
  const dragOver = !!S.ui.dragGuiTab && S.ui.dragOverGuiTab === sid && !dragging;
  // WP-91103A Slice 4B: every tab is a drag source/target and carries
  // move-left/move-right buttons plus Alt+ArrowLeft/Right for keyboard users.
  const moveTab = (delta) => (e) => {
    stop(e);
    moveGuiTab(sid, delta);
  };
  const tabKey = (e) => {
    if (e.altKey && !e.ctrlKey && !e.metaKey
        && (e.key === 'ArrowLeft' || e.key === 'ArrowRight')) {
      e.preventDefault();
      e.stopPropagation();
      moveGuiTab(sid, e.key === 'ArrowLeft' ? -1 : 1);
    }
  };
  const onDragStart = (e) => {
    if (renaming) { try { e.preventDefault(); } catch (err) {} return; }
    S.ui.dragGuiTab = sid;
    S.ui.dragOverGuiTab = '';
    try {
      e.dataTransfer.setData('text/plain', sid);
      e.dataTransfer.effectAllowed = 'move';
    } catch (err) {}
    emit();
  };
  const onDragOver = (e) => {
    if (!S.ui.dragGuiTab || S.ui.dragGuiTab === sid) return;
    e.preventDefault();
    try { e.dataTransfer.dropEffect = 'move'; } catch (err) {}
    if (S.ui.dragOverGuiTab !== sid) { S.ui.dragOverGuiTab = sid; emit(); }
  };
  const onDrop = (e) => {
    e.preventDefault();
    e.stopPropagation();
    let from = '';
    try { from = String(e.dataTransfer.getData('text/plain') || ''); } catch (err) {}
    if (!from) from = String(S.ui.dragGuiTab || '');
    clearTabDrag();
    dropGuiTab(from, sid);
  };
  const onDragEnd = () => {
    if (S.ui.dragGuiTab || S.ui.dragOverGuiTab) { clearTabDrag(); emit(); }
  };
  // WP-9902: a double-click (click `detail` >= 2) starts the inline rename and
  // must never re-trigger the tab switch; a single plain click still switches.
  const switchOnce = (e) => {
    if (e && e.detail > 1) return;
    onSwitch(sid);
  };
  const stop = (e) => e.stopPropagation();
  return html`
    <div class=${'sess-tab' + (active ? ' on' : '') + (dragging ? ' dragging' : '')
            + (dragOver ? ' drag-over' : '')}
         data-session-id=${sid}
         data-rename-active=${renaming ? 'true' : null}
         draggable=${renaming ? null : 'true'}
         onDragStart=${onDragStart}
         onDragOver=${onDragOver}
         onDrop=${onDrop}
         onDragEnd=${onDragEnd}>
      ${renaming ? html`
        <input type="text" class="sess-tab-rename-input" data-session-id=${sid}
               value=${S.ui.guiTabRenameDraft}
               aria-label=${PDC.t('gui.session.rename_tab', null, 'Rename this session tab')}
               title=${PDC.t('gui.session.rename_hint', null, 'Enter saves · Escape cancels')}
               onInput=${(e) => { S.ui.guiTabRenameDraft = e.target.value; emit(); }}
               onKeyDown=${(e) => {
                 if (e.key === 'Enter') { e.preventDefault(); saveGuiTabRename(row); }
                 else if (e.key === 'Escape') { e.preventDefault(); cancelGuiTabRename(); }
                 stop(e);
               }}
               onDblClick=${stop}
               onBlur=${() => {
                 const draft = String(S.ui.guiTabRenameDraft || '').trim();
                 if (draft && draft !== (row.title || sid)) saveGuiTabRename(row);
                 else cancelGuiTabRename();
               }} />`
      : html`
      <button class="sess-tab-main" role="tab" aria-selected=${active ? 'true' : 'false'}
              tabIndex=${active ? 0 : -1}
              title=${(row.root || row.title) + ' \u2014 ' + st.label + '\n'
                      + PDC.t('gui.session.rename_dblclick', null, 'Double-click to rename')}
              onClick=${switchOnce}
              onDblClick=${() => startGuiTabRename(row)}
              onKeyDown=${tabKey}>
        <span class=${'sess-status ' + st.cls} title=${st.label} aria-label=${st.label}>${st.glyph}</span>
        ${urgentBadge}
        <span class="sess-tab-title">${row.title || sid}</span>
      </button>`}
      <button class="sess-tab-move-left" data-session-id=${sid}
              disabled=${idx <= 0 ? 'true' : null}
              title=${PDC.t('gui.session.move_left', null, 'Move tab left')}
              aria-label=${PDC.t('gui.session.move_left', null, 'Move tab left')}
              onClick=${moveTab(-1)}>\u2039</button>
      <button class="sess-tab-move-right" data-session-id=${sid}
              disabled=${idx >= total - 1 ? 'true' : null}
              title=${PDC.t('gui.session.move_right', null, 'Move tab right')}
              aria-label=${PDC.t('gui.session.move_right', null, 'Move tab right')}
              onClick=${moveTab(1)}>\u203a</button>
      <button class="sess-tab-rename" data-session-id=${sid}
              title=${PDC.t('gui.session.rename_tab', null, 'Rename this session tab')}
              aria-label=${PDC.t('gui.session.rename_tab', null, 'Rename this session tab')}
              onClick=${(e) => { stop(e); startGuiTabRename(row); }}>\u270e</button>
      <button class="sess-tab-close" data-session-id=${sid}
              title=${PDC.t('gui.session.close', null, 'Close tab')}
              aria-label=${PDC.t('gui.session.close', null, 'Close tab')}
              onClick=${(e) => { stop(e); onClose(sid); }}>\u00d7</button>
    </div>`;
}

const SESSIONS_PAGE_SIZE = 50;
// #sessionSearch debounce = 80 ms (instant-feel search + quick filters share it).
const SEARCH_DEBOUNCE_MS = 80;
const PINNED_WS_KEY = 'pdc_pinned_projects_v1';
const UNFILED_KEY = '__unfiled__';
const ATTN_STATES = new Set(['running', 'waiting_permission', 'waiting_review',
  'failed', 'blocked', 'paused_rate_limit', 'waiting_subagent']);
let recentReqSeq = 0;
let searchReqSeq = 0;
let sessionFilterTimer = 0;

function archivedFilter() {
  return String((S.ui && S.ui.sessionArchived) || '0');
}

function ensureOrgState() {
  const u = S.ui;
  if (!u.sessionFilters) u.sessionFilters = { folder: '', tag: '', branch: '', model: '' };
  if (!u.sessionSelection) u.sessionSelection = new Set();
  if (!u.sessionFolderRows) u.sessionFolderRows = [];
  if (!u.sessionGroupsOpen) {
    u.sessionGroupsOpen = { pinned: true, folders: true, needs_attention: true, active: true, archived: false };
  }
  if (!u.sessionFolderOpen) u.sessionFolderOpen = {};
  if (u.renamingSession === undefined) u.renamingSession = '';
  if (u.sessionRenameDraft === undefined) u.sessionRenameDraft = '';
  if (u.renamingGuiTab === undefined) u.renamingGuiTab = '';
  if (u.guiTabRenameDraft === undefined) u.guiTabRenameDraft = '';
  // WP-91103A Slice 4B: HTML5 drag-and-drop tab reorder state (classes
  // `dragging` / `drag-over` are derived from these in SessionTabItem).
  if (u.dragGuiTab === undefined) u.dragGuiTab = '';
  if (u.dragOverGuiTab === undefined) u.dragOverGuiTab = '';
  if (!u.sessionTagDrafts) u.sessionTagDrafts = {};
  if (u.linkedSessionId === undefined) u.linkedSessionId = '';
  if (u.linkedData === undefined) u.linkedData = null;
  if (u.wsBranch === undefined) u.wsBranch = '';
  if (u.wsWorktreeCount === undefined) u.wsWorktreeCount = -1;
  if (!u.wsWorktrees) u.wsWorktrees = [];
  if (u.sessionSearchMs === undefined) u.sessionSearchMs = 0;
  // WP-9902: unified project inbox + attention-preserving supervision state.
  // Everything lives inside the existing sidebar hierarchy (Invariant 7: no
  // second topbar); the panel is collapsed until there is something to see.
  if (!u.inbox) {
    u.inbox = {
      open: false, loading: false, loaded: false, error: '',
      groups: [], total: 0, details: {}, expanded: {}, busy: {},
      query: '', focusReq: '', focusSession: '', focusApplied: false,
    };
  }
  if (!u.inboxSupervision) {
    u.inboxSupervision = { loading: false, error: '', data: null, promoting: false };
  }
}

// ------------------------------------------------ workspace switcher (6A) ---
// Canonicalize a workspace path: trim, backslash -> slash, collapse duplicate
// separators, strip trailing slashes and resolve simple . / .. segments.
// Windows-style drive paths compare case-insensitively; POSIX stays exact.
function normalizeWorkspacePath(raw) {
  let p = String(raw == null ? '' : raw).trim();
  if (!p) return '';
  p = p.replace(/\\/g, '/').replace(/\/+/g, '/');
  while (p.length > 1 && p.endsWith('/')) p = p.slice(0, -1);
  if (!p || p === '/') return p === '/' ? '/' : '';
  let prefix = '';
  if (/^[a-z]:$/i.test(p.slice(0, 2)) && p[2] === '/') {
    prefix = p.slice(0, 2).toLowerCase();
    p = p.slice(2);
  }
  const rooted = p.startsWith('/');
  const stack = [];
  for (const seg of p.split('/')) {
    if (!seg || seg === '.') continue;
    if (seg === '..') {
      if (stack.length && stack[stack.length - 1] !== '..') stack.pop();
      else if (!rooted && !prefix) stack.push('..');
    } else stack.push(seg);
  }
  let out = stack.join('/');
  if (rooted) out = '/' + out;
  else if (prefix) out = prefix + '/' + out;
  return out;
}

function dedupeWorkspacePaths(paths) {
  const seen = new Set();
  const out = [];
  (Array.isArray(paths) ? paths : []).forEach((raw) => {
    const norm = normalizeWorkspacePath(raw);
    if (!norm) return;
    const key = /^[a-z]:/i.test(norm) ? norm.toLowerCase() : norm;
    if (seen.has(key)) return;
    seen.add(key);
    out.push(norm);
  });
  return out;
}

function workspaceLabel(p) {
  const parts = String(p || '').split('/');
  return parts[parts.length - 1] || String(p || '');
}

function workspaceParentDir(p) {
  const parts = String(p || '').split('/');
  return parts.length > 1 ? parts.slice(0, -1).join('/') : '';
}

function readPinnedWorkspaces() {
  let parsed = null;
  try { parsed = JSON.parse(lsGet(PINNED_WS_KEY, '[]')); } catch (e) { parsed = null; }
  return Array.isArray(parsed) ? parsed.filter((k) => typeof k === 'string') : [];
}

function writePinnedWorkspaces(keys) {
  lsSet(PINNED_WS_KEY, JSON.stringify(keys.slice(0, 24)));
}

function togglePinnedWorkspace(key) {
  if (!key) return;
  const cur = readPinnedWorkspaces();
  const idx = cur.indexOf(key);
  if (idx >= 0) cur.splice(idx, 1); else cur.unshift(key);
  writePinnedWorkspaces(cur);
  emit();
}

function workspaceEntries() {
  const s = S.status || {};
  const raw = [];
  if (s.root) raw.push(s.root);
  (Array.isArray(s.recent) ? s.recent : []).forEach((p) => { if (p) raw.push(p); });
  const paths = dedupeWorkspacePaths(raw);
  const currentKey = /^[a-z]:/i.test(normalizeWorkspacePath(s.root || ''))
    ? normalizeWorkspacePath(s.root || '').toLowerCase()
    : normalizeWorkspacePath(s.root || '');
  const pinned = readPinnedWorkspaces();
  return paths.map((p) => {
    const key = /^[a-z]:/i.test(p) ? p.toLowerCase() : p;
    return {
      path: p,
      key,
      pinned: pinned.indexOf(key) >= 0,
      current: key === currentKey && !!currentKey,
      name: workspaceLabel(p),
      group: workspaceParentDir(p),
    };
  }).sort((a, b) => {
    if (a.pinned !== b.pinned) return a.pinned ? -1 : 1;
    if (a.current !== b.current) return a.current ? -1 : 1;
    return a.path.localeCompare(b.path);
  });
}

function loadWorkspaceBadges(force) {
  const rootKey = normalizeWorkspacePath((S.status && S.status.root) || '');
  // A workspace switch invalidates the workspace-scoped linked drawer: drop
  // it so stale cleanup offers can never target the new project root.
  if (S.ui.wsBadgesFor !== undefined && S.ui.wsBadgesFor !== rootKey
    && (S.ui.linkedSessionId || S.ui.linkedData)) {
    S.ui.linkedSessionId = '';
    S.ui.linkedData = null;
  }
  if (!rootKey) {
    S.ui.wsBranch = '';
    S.ui.wsWorktreeCount = -1;
    S.ui.wsWorktrees = [];
    emit();
    return;
  }
  if (!force && S.ui.wsBadgesFor === rootKey) return;
  S.ui.wsBadgesFor = rootKey;
  PDC.api('/api/git/status').then((j) => {
    if (currentWorkspaceKey() !== rootKey) return;
    S.ui.wsBranch = (j && j.ok && j.branch) ? String(j.branch) : '';
    emit();
  }, () => {});
  PDC.api('/api/worktrees').then((j) => {
    if (currentWorkspaceKey() !== rootKey) return;
    const list = (j && j.ok && Array.isArray(j.worktrees)) ? j.worktrees : [];
    S.ui.wsWorktrees = list;
    S.ui.wsWorktreeCount = (j && j.ok) ? list.length : -1;
    emit();
  }, () => {});
}

function WorkspaceSwitcher() {
  // Selectors contract: #workspaceSwitcher, .ws-switcher, .ws-project,
  // [data-workspace-path], [data-ws-pinned="1"], .ws-group, .ws-branch-badge,
  // .ws-worktree-badge (also styled in styles/components.css).
  ensureOrgState();
  const entries = workspaceEntries();
  const branch = S.ui.wsBranch || '';
  const wtCount = Number(S.ui.wsWorktreeCount);
  const branchTitle = branch
    ? PDC.t('gui.workspace.branch', null, 'Git branch') + ': ' + branch
    : PDC.t('gui.workspace.branch', null, 'Git branch');
  const wtTitle = PDC.t('gui.workspace.worktree', null, 'Worktrees')
    + (wtCount >= 0 ? ': ' + wtCount : '');
  return html`
    <div id="workspaceSwitcher" class="ws-switcher" role="group"
         aria-label=${PDC.t('gui.workspace.title', null, 'Workspace')}>
      <div class="ws-switcher-head">
        <span class="ws-title">${PDC.t('gui.workspace.title', null, 'Workspace')}</span>
        ${branch ? html`<span class="ws-branch-badge" title=${branchTitle}>${branch}</span>` : null}
        ${wtCount >= 0 ? html`<span class="ws-worktree-badge" title=${wtTitle}>${
          PDC.t('gui.workspace.worktree', null, 'Worktrees') + ' ' + wtCount}</span>` : null}
      </div>
      ${entries.length ? html`
        <div class="ws-list" role="list">
          ${entries.map((e) => html`
            <div key=${e.key} class=${'ws-project' + (e.current ? ' on' : '')} role="listitem">
              <button type="button" class="ws-open" data-workspace-path=${e.path}
                      aria-current=${e.current ? 'true' : null}
                      title=${e.path}
                      onClick=${() => {
                        // Switching workspaces invalidates the workspace-scoped
                        // linked drawer; drop it before the new root opens.
                        S.ui.linkedSessionId = '';
                        S.ui.linkedData = null;
                        openProject(e.path, S.ui.pendingProfile || '');
                      }}>
                <span class="ws-name">${e.name}</span>
                ${e.group ? html`<span class="ws-group">${e.group}</span>` : null}
              </button>
              <button type="button" class="ghost small ws-pin" data-ws-pinned="1"
                      aria-pressed=${e.pinned ? 'true' : 'false'}
                      title=${e.pinned
                        ? PDC.t('gui.workspace.unpin', null, 'Unpin workspace')
                        : PDC.t('gui.workspace.pin', null, 'Pin workspace')}
                      aria-label=${(e.pinned
                        ? PDC.t('gui.workspace.unpin', null, 'Unpin workspace')
                        : PDC.t('gui.workspace.pin', null, 'Pin workspace')) + ': ' + e.name}
                      onClick=${() => togglePinnedWorkspace(e.key)}>${e.pinned ? '\u2605' : '\u2606'}</button>
            </div>`)}
        </div>`
        : html`<div class="ws-empty">${PDC.t('gui.workspace.empty', null, 'No workspaces yet.')}</div>`}
    </div>`;
}

// --------------------------------------------------- filters & fast search ---
function sessionFilterParams() {
  ensureOrgState();
  const f = S.ui.sessionFilters;
  const parts = [];
  if (f.folder) parts.push('folder=' + encodeURIComponent(f.folder));
  if (f.tag) parts.push('tag=' + encodeURIComponent(f.tag));
  if (f.branch) parts.push('branch=' + encodeURIComponent(f.branch));
  if (f.model) parts.push('model=' + encodeURIComponent(f.model));
  return parts;
}

function activeSessionFilterCount() {
  ensureOrgState();
  const f = S.ui.sessionFilters;
  const n = ['folder', 'tag', 'branch', 'model'].filter((k) => f[k]).length;
  return n + (archivedFilter() !== '0' ? 1 : 0);
}

function applySessionFilters() {
  S.ui.sessionRecent = [];
  S.ui.sessionHits = null;
  S.ui.sessionHasMore = false;
  S.ui.sessionSearchHasMore = false;
  S.ui.sessionSearchOffset = 0;
  emit();
  loadRecentSessions();
  if ((S.ui.sessionQuery || '').trim()) runSessionSearch();
}

function setSessionFilter(key, value) {
  ensureOrgState();
  const v = String(value == null ? '' : value);
  if (String(S.ui.sessionFilters[key] || '') === v) return;
  S.ui.sessionFilters[key] = v;
  clearTimeout(sessionFilterTimer);
  sessionFilterTimer = setTimeout(applySessionFilters, SEARCH_DEBOUNCE_MS);
  emit();
}

function clearSessionFilters() {
  ensureOrgState();
  const hadFilters = activeSessionFilterCount() > 0;
  S.ui.sessionFilters = { folder: '', tag: '', branch: '', model: '' };
  if (archivedFilter() !== '0') setArchivedFilter('0');
  else if (hadFilters) applySessionFilters();
  emit();
}

function loadRecentSessions(opts) {
  const append = !!(opts && opts.append);
  const arch = archivedFilter();
  const prev = Array.isArray(S.ui.sessionRecent) ? S.ui.sessionRecent : [];
  const offset = append ? prev.length : 0;
  const limit = append ? SESSIONS_PAGE_SIZE : Math.max(SESSIONS_PAGE_SIZE, prev.length || SESSIONS_PAGE_SIZE);
  const seq = ++recentReqSeq;
  ensureOrgState();
  S.ui.sessionLoading = true;
  S.ui.sessionError = '';
  emit();
  const extra = sessionFilterParams();
  const url = '/api/sessions?archived=' + encodeURIComponent(arch)
    + (extra.length ? '&' + extra.join('&') : '')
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
  ensureOrgState();
  S.ui.sessionSearchLoading = true;
  S.ui.sessionSearchError = '';
  emit();
  const extra = sessionFilterParams();
  const started = (typeof performance !== 'undefined' && performance.now)
    ? performance.now() : Date.now();
  const url = '/api/sessions/search?q=' + encodeURIComponent(text)
    + '&scope=repo&archived=' + encodeURIComponent(arch)
    + (extra.length ? '&' + extra.join('&') : '')
    + '&limit=' + limit + '&offset=' + offset;
  return PDC.api(url).then((j) => {
    if (seq !== searchReqSeq || (S.ui.sessionQuery || '').trim() !== text || archivedFilter() !== arch) return;
    const ended = (typeof performance !== 'undefined' && performance.now)
      ? performance.now() : Date.now();
    S.ui.sessionSearchMs = Math.max(1, Math.round(ended - started));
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

let sessionSearchTimer = 0;
function setSessionQuery(q) {
  S.ui.sessionQuery = q;
  clearTimeout(sessionSearchTimer);
  sessionSearchTimer = setTimeout(() => runSessionSearch(), SEARCH_DEBOUNCE_MS);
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

function loadSessionFolders() {
  return PDC.api('/api/sessions/folders').then((j) => {
    if (j && j.ok) {
      const raw = Array.isArray(j.folders) ? j.folders : [];
      const names = raw.map((f) => (f && typeof f === 'object')
        ? String(f.name || '') : String(f || '')).filter(Boolean);
      S.ui.sessionFolderRows = names.sort((a, b) => a.localeCompare(b));
      emit();
    }
    return j;
  }, () => null);
}

function toggleSessionsSidebar() {
  ensureOrgState();
  S.ui.sessionsOpen = !S.ui.sessionsOpen;
  if (S.ui.sessionsOpen) {
    loadRecentSessions();
    loadSessionFolders();
    loadWorkspaceBadges();
  }
  emit();
}

// ----------------------------------------------------- grouped hierarchy -----
// Collapsible sections carry data-session-group="pinned" | "folders" |
// "needs_attention" | "active" | "archived"; the open map starts with the
// archived section collapsed (archived: false) so the rail stays scannable.
// Every row lands in exactly one bucket. Grouping priority is pinned first,
// then archived, then needs_attention, then folder sections, then active
// (archived stays collapsed by default and pinned sessions are never
// duplicated). Fork/subagent children nest under their parent instead of
// repeating at top level; parent chains render recursively (P > C > D shows
// every generation). Parent CYCLES (A <-> B) are broken by promoting the
// oldest / lowest-id member of each cycle to top level, so every session id
// still renders exactly once and nothing loops forever. childrenByParent is
// a plain object (parent id -> direct children) so callers can iterate it
// with Object.entries.
function groupSessionRows(rows) {
  // Self-contained on purpose: reviewers extract and run this helper under
  // node without the module scope, so the attention-state set stays inline.
  const ATTENTION = new Set(['running', 'waiting_permission', 'waiting_review',
    'failed', 'blocked', 'paused_rate_limit', 'waiting_subagent']);
  const list = (Array.isArray(rows) ? rows : []).filter((r) => r && r.session_id);
  const present = new Set(list.map((r) => r.session_id));
  // child id -> parent id, only for edges whose parent is in this page.
  const parentEdge = new Map();
  list.forEach((r) => {
    const pid = String(r.parent_session_id || '');
    if (pid && pid !== r.session_id && present.has(pid)) {
      parentEdge.set(r.session_id, pid);
    }
  });
  // Break cycles: find every node that sits on a parent cycle, then promote
  // the oldest (falling back to lowest id) member of each cycle to top level
  // by cutting its outgoing parent edge. Chains hanging off the cycle stay
  // nested under it, so no row is lost and no render can loop forever.
  const cycleMembers = new Set();
  parentEdge.forEach((pid, sid) => {
    const seen = new Set();
    let cur = sid;
    while (parentEdge.has(cur) && !seen.has(cur) && seen.size <= list.length) {
      seen.add(cur);
      cur = parentEdge.get(cur);
    }
    if (seen.has(cur)) {
      let c = cur;
      const cyc = [];
      do {
        cyc.push(c);
        c = parentEdge.get(c);
      } while (c !== cur && cyc.length <= list.length);
      cyc.forEach((m) => cycleMembers.add(m));
    }
  });
  const cycleRoots = new Set();
  if (cycleMembers.size) {
    const processed = new Set();
    cycleMembers.forEach((start) => {
      if (processed.has(start)) return;
      const cyc = [];
      let c = start;
      do {
        if (!processed.has(c)) cyc.push(c);
        processed.add(c);
        c = parentEdge.get(c);
      } while (c !== start && cyc.length <= list.length);
      const byAge = (a, b) => {
        const rowA = list.find((r) => r.session_id === a) || {};
        const rowB = list.find((r) => r.session_id === b) || {};
        const ta = Number(rowA.created_at || rowA.updated_at || 0);
        const tb = Number(rowB.created_at || rowB.updated_at || 0);
        if (ta !== tb) return ta - tb;
        return String(a).localeCompare(String(b));
      };
      cyc.sort(byAge);
      if (cyc.length) cycleRoots.add(cyc[0]);
    });
  }
  const childrenByParent = {};
  const top = [];
  list.forEach((r) => {
    const pid = parentEdge.get(r.session_id);
    if (pid && !cycleRoots.has(r.session_id)) {
      if (!childrenByParent[pid]) childrenByParent[pid] = [];
      childrenByParent[pid].push(r);
    } else {
      top.push(r);
    }
  });
  const byRecency = (a, b) => (Number(b.updated_at || b.created_at || 0)
    - Number(a.updated_at || a.created_at || 0));
  const childSort = (a, b) => {
    const sa = Number(a.subagent_seq || 0);
    const sb = Number(b.subagent_seq || 0);
    if (sa > 0 && sb > 0 && sa !== sb) return sa - sb;
    return byRecency(a, b);
  };
  Object.keys(childrenByParent).forEach((pid) => {
    childrenByParent[pid].sort(childSort);
  });
  const buckets = { pinned: [], folders: {}, active: [], needs_attention: [], archived: [] };
  top.forEach((r) => {
    if (r.pinned) { buckets.pinned.push(r); return; }
    if (r.archived) { buckets.archived.push(r); return; }
    const st = String(r.status || r.attention_state || r.status_badge || '')
      .trim().toLowerCase();
    const stLive = st !== 'idle'
      ? st
      : String(r.status_badge || r.attention_state || '').trim().toLowerCase();
    if (ATTENTION.has(stLive)) { buckets.needs_attention.push(r); return; }
    const folder = String(r.folder_name || r.folder || '').trim();
    if (folder) {
      if (!buckets.folders[folder]) buckets.folders[folder] = [];
      buckets.folders[folder].push(r);
    } else {
      buckets.active.push(r);
    }
  });
  buckets.pinned.sort(byRecency);
  buckets.active.sort(byRecency);
  buckets.needs_attention.sort(byRecency);
  buckets.archived.sort(byRecency);
  const folders = Object.keys(buckets.folders).sort((a, b) => a.localeCompare(b))
    .map((name) => ({ name, rows: buckets.folders[name].sort(byRecency) }));
  return {
    pinned: buckets.pinned,
    folders,
    active: buckets.active,
    needs_attention: buckets.needs_attention,
    archived: buckets.archived,
    childrenByParent,
  };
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

function toggleSessionSection(key, folderName) {
  ensureOrgState();
  if (folderName) {
    S.ui.sessionFolderOpen[folderName] = !S.ui.sessionFolderOpen[folderName];
  } else {
    S.ui.sessionGroupsOpen[key] = !S.ui.sessionGroupsOpen[key];
  }
  emit();
}

// ------------------------------------------------------- org row actions -----
function refreshSessions() {
  loadRecentSessions();
  if ((S.ui.sessionQuery || '').trim()) runSessionSearch();
  loadSessionFolders();
  emit();
}

function postSessionKind(row, kind, body) {
  const sid = encodeURIComponent(row.session_id);
  return PDC.api(`/api/sessions/${sid}/${kind}`, body).then((j) => {
    if (!j || !j.ok) {
      PDC.toast((j && j.detail) || PDC.t('gui.session.action_error', null, 'Could not update that session.'), true);
      return;
    }
    refreshSessions();
  }, () => PDC.toast(PDC.t('gui.session.action_error', null, 'Could not update that session.'), true));
}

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
      S.ui.sessionSelection.delete(row.session_id);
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

function startSessionRename(row) {
  ensureOrgState();
  S.ui.renamingGuiTab = '';
  S.ui.guiTabRenameDraft = '';
  S.ui.renamingSession = row.session_id;
  S.ui.sessionRenameDraft = row.title || '';
  emit();
  focusRenameEditor('.sess-rename-input', row.session_id);
}

function cancelSessionRename() {
  S.ui.renamingSession = '';
  S.ui.sessionRenameDraft = '';
  emit();
}

function saveSessionRename(row) {
  const title = String(S.ui.sessionRenameDraft || '').trim();
  if (!title) { cancelSessionRename(); return; }
  const sid = encodeURIComponent(row.session_id);
  PDC.api(`/api/sessions/${sid}/rename`, { title }).then((j) => {
    if (!j || !j.ok) {
      PDC.toast((j && j.detail) || PDC.t('gui.session.action_error', null, 'Could not update that session.'), true);
      return;
    }
    cancelSessionRename();
    refreshSessions();
  }, () => PDC.toast(PDC.t('gui.session.action_error', null, 'Could not update that session.'), true));
}

// ---- WP-9902 Part A: inline rename right on the session tab bar -------------
// Tab rows are GUI SessionRegistry tabs (`gui-*` ids), a different id space
// from SessionStore rows, so they persist through their own additive route
// (`POST /api/sessions/gui-tab/<id>/rename`) instead of the store rename.
function startGuiTabRename(row) {
  if (!row || !row.session_id) return;
  ensureOrgState();
  S.ui.renamingSession = '';
  S.ui.sessionRenameDraft = '';
  S.ui.renamingGuiTab = row.session_id;
  S.ui.guiTabRenameDraft = row.title || row.session_id || '';
  emit();
  focusRenameEditor('.sess-tab-rename-input', row.session_id);
}

function cancelGuiTabRename() {
  S.ui.renamingGuiTab = '';
  S.ui.guiTabRenameDraft = '';
  emit();
}

function saveGuiTabRename(row) {
  const title = String(S.ui.guiTabRenameDraft || '').trim();
  if (!title || title === row.title) { cancelGuiTabRename(); return; }
  const sid = encodeURIComponent(row.session_id);
  PDC.api(`/api/sessions/gui-tab/${sid}/rename`, { title }).then((j) => {
    if (!j || !j.ok) {
      PDC.toast((j && j.detail) || PDC.t('gui.session.action_error', null, 'Could not update that session.'), true);
      cancelGuiTabRename();
      return;
    }
    S.ui.renamingGuiTab = '';
    S.ui.guiTabRenameDraft = '';
    // Server truth (registry State title) — a reload keeps showing it.
    if (Array.isArray(j.sessions)) S.guiSessions = j.sessions;
    else {
      const i = S.guiSessions.findIndex((r) => r.session_id === row.session_id);
      if (i >= 0) S.guiSessions = S.guiSessions.map((r, k) => (
        k === i ? { ...r, title } : r));
    }
    emit();
  }, () => {
    PDC.toast(PDC.t('gui.session.action_error', null, 'Could not update that session.'), true);
    cancelGuiTabRename();
  });
}

function focusRenameEditor(selector, sid) {
  setTimeout(() => {
    try {
      const safe = String(sid || '').replace(/[^A-Za-z0-9_.-]/g, '');
      const el = document.querySelector(
        selector + '[data-session-id="' + safe + '"]');
      if (!el) return;
      el.focus();
      el.select();
    } catch (err) {}
  }, 0);
}

function sessionSetFolder(row, folder) {
  const sid = encodeURIComponent(row.session_id);
  return PDC.api(`/api/sessions/${sid}/folder`, { folder: folder || '' }).then((j) => {
    if (!j || !j.ok) {
      PDC.toast((j && j.detail) || PDC.t('gui.session.action_error', null, 'Could not update that session.'), true);
      return;
    }
    refreshSessions();
  }, () => PDC.toast(PDC.t('gui.session.action_error', null, 'Could not update that session.'), true));
}

function sessionCreateFolder() {
  PDC.prompt(PDC.t('gui.session.folder_name', null, 'New folder name'), '').then((name) => {
    const clean = String(name || '').trim();
    if (!clean) return;
    PDC.api('/api/sessions/folders', { action: 'create', name: clean }).then((j) => {
      if (!j || !j.ok) {
        PDC.toast((j && j.detail) || PDC.t('gui.session.action_error', null, 'Could not update that session.'), true);
        return;
      }
      loadSessionFolders();
      emit();
    }, () => PDC.toast(PDC.t('gui.session.action_error', null, 'Could not update that session.'), true));
  });
}

function sessionSetTags(row, body) {
  const sid = encodeURIComponent(row.session_id);
  return PDC.api(`/api/sessions/${sid}/tags`, body).then((j) => {
    if (!j || !j.ok) {
      PDC.toast((j && j.detail) || PDC.t('gui.session.action_error', null, 'Could not update that session.'), true);
      return;
    }
    refreshSessions();
  }, () => PDC.toast(PDC.t('gui.session.action_error', null, 'Could not update that session.'), true));
}

function sessionAddTag(row, raw) {
  const tag = String(raw || '').trim();
  if (!tag || !row) return;
  S.ui.sessionTagDrafts[row.session_id] = '';
  sessionSetTags(row, { add: [tag] });
}

function sessionRemoveTag(row, tag) {
  if (!row || !tag) return;
  sessionSetTags(row, { remove: [tag] });
}

function toggleSessionSelect(sid, checked) {
  ensureOrgState();
  if (checked) S.ui.sessionSelection.add(sid);
  else S.ui.sessionSelection.delete(sid);
  emit();
}

function clearSessionSelection() {
  S.ui.sessionSelection = new Set();
  emit();
}

// Bulk archive/delete always confirm through an explicit modal whose Cancel
// stays the plain common.cancel label across every persona pack (no
// PDC.personaLabel is ever consulted here).
function sessionBulkConfirm(action, count) {
  return new Promise((resolve) => {
    const isDelete = action === 'delete';
    const title = PDC.t(isDelete ? 'gui.session.bulk_delete' : 'gui.session.bulk_archive', null,
      isDelete ? 'Delete sessions' : 'Archive sessions');
    const msg = PDC.t(isDelete ? 'gui.session.bulk_confirm_delete' : 'gui.session.bulk_confirm_archive',
      { count },
      isDelete
        ? 'Permanently delete {count} selected sessions? This cannot be undone.'
        : 'Archive {count} selected sessions?');
    // PDC.modal takes plain DOM children (not preact vnodes), so build the
    // body with the DOM helper.
    PDC.modal(title, PDC.h('p', { text: msg, style: 'white-space:pre-wrap;margin:0' }), [
      { label: PDC.t('common.cancel', null, 'Cancel'), noPersona: true, onclick: () => resolve(false) },
      { label: title, danger: isDelete, noPersona: true, onclick: () => resolve(true) },
    ], { narrow: true, onClose: () => resolve(false) });
  });
}

function sessionBulk(action) {
  ensureOrgState();
  const ids = Array.from(S.ui.sessionSelection);
  if (!ids.length) return;
  sessionBulkConfirm(action, ids.length).then((ok) => {
    if (!ok) return;
    PDC.api('/api/sessions/bulk', { action: action, session_ids: ids }).then((j) => {
      if (!j || !j.ok) {
        PDC.toast((j && j.detail) || PDC.t('gui.session.action_error', null, 'Could not update that session.'), true);
        return;
      }
      S.ui.sessionSelection = new Set();
      refreshSessions();
    }, () => PDC.toast(PDC.t('gui.session.action_error', null, 'Could not update that session.'), true));
  });
}

// ------------------------------------ linked worktrees & checkpoints drawer ---
function findSessionRow(sid) {
  const pools = [S.ui.sessionRecent, S.ui.sessionHits];
  for (const pool of pools) {
    if (!Array.isArray(pool)) continue;
    const hit = pool.find((r) => r && r.session_id === sid);
    if (hit) return hit;
  }
  return null;
}

// The linked drawer is workspace-scoped: every async step captures the root
// key it started under and ignores responses that arrive after a workspace
// switch, so stale worktree/checkpoint data can never offer cleanup against
// the new project root.
function currentWorkspaceKey() {
  return normalizeWorkspacePath((S.status && S.status.root) || '');
}

function closeLinkedDrawer() {
  S.ui.linkedSessionId = '';
  S.ui.linkedData = null;
  emit();
}

function openLinkedDrawer(sid) {
  ensureOrgState();
  const rootKey = currentWorkspaceKey();
  S.ui.linkedSessionId = sid;
  S.ui.linkedData = { sid: sid, rootKey: rootKey, row: findSessionRow(sid),
    worktrees: [], checkpoints: [], loading: true, error: '' };
  emit();
  // Refresh the session rows first: worktree links and statuses can change
  // between the last list load and this drawer opening.
  loadRecentSessions().then(() => {
    if (!S.ui.linkedData || S.ui.linkedData.sid !== sid
      || S.ui.linkedData.rootKey !== rootKey || currentWorkspaceKey() !== rootKey) return;
    S.ui.linkedData.row = findSessionRow(sid);
    fetchLinkedData(sid, rootKey);
  }, () => fetchLinkedData(sid, rootKey));
}

function fetchLinkedData(sid, rootKey) {
  const stale = () => (!S.ui.linkedData || S.ui.linkedData.sid !== sid
    || S.ui.linkedData.rootKey !== rootKey || currentWorkspaceKey() !== rootKey);
  PDC.api('/api/worktrees').then((j) => {
    if (stale()) return;
    S.ui.linkedData.worktrees = (j && j.ok && Array.isArray(j.worktrees)) ? j.worktrees : [];
    if (j && !j.ok) S.ui.linkedData.error = String(j.detail || '');
    S.ui.linkedData.loading = false;
    emit();
  }, () => {
    if (stale()) return;
    S.ui.linkedData.loading = false;
    S.ui.linkedData.error = PDC.t('errors.connection_failed', null, 'Connection failed.');
    emit();
  });
  PDC.api('/api/checkpoints').then((j) => {
    if (stale()) return;
    S.ui.linkedData.checkpoints = (j && j.ok && Array.isArray(j.checkpoints)) ? j.checkpoints : [];
    S.ui.linkedData.loading = false;
    emit();
  }, () => {
    if (stale()) return;
    S.ui.linkedData.loading = false;
    S.ui.linkedData.error = PDC.t('errors.connection_failed', null, 'Connection failed.');
    emit();
  });
}

function toggleLinkedDrawer(sid) {
  ensureOrgState();
  if (S.ui.linkedSessionId === sid) { closeLinkedDrawer(); return; }
  openLinkedDrawer(sid);
}

function baseName(p) {
  return String(p || '').replace(/[\\/]+$/, '').split(/[\\/]/).pop() || '';
}

function worktreesForSession(row, worktrees) {
  if (!row || !Array.isArray(worktrees)) return [];
  const base = baseName(row.worktree_path || '');
  if (!base) return [];
  return worktrees.filter((wt) => !!wt && (wt.name === base || baseName(wt.path) === base));
}

function checkpointsForSession(row, checkpoints) {
  if (!row || !Array.isArray(checkpoints)) return [];
  const sid = String(row.session_id || '');
  const head = String(row.head_turn_id || '');
  return checkpoints.filter((cp) => !!cp && (
    String(cp.session_id || '') === sid
    || (!!head && String(cp.root_task_id || '') === head)
    || String(cp.root_task_id || '') === sid));
}

function cpStamp(cp) {
  const raw = cp && (cp.timestamp || cp.time || cp.ts || cp.created_at);
  const n = Date.parse(String(raw || ''));
  if (Number.isFinite(n)) return formatSessionTime(n / 1000);
  return String(raw || '');
}

// One-click safe cleanup: a dry-run diff preview first, then an explicit
// confirm modal with a plain Cancel; the delete itself never runs without
// that preview + confirmation.
function worktreeCleanup(wt) {
  if (!wt || !wt.name) return;
  const wtName = encodeURIComponent(wt.name);
  PDC.api(`/api/worktrees/${wtName}/diff`).then((j) => {
    if (!j || !j.ok) {
      PDC.toast((j && j.detail) || PDC.t('gui.session.action_error', null, 'Could not update that session.'), true);
      return;
    }
    const files = Array.isArray(j.files_changed) ? j.files_changed : [];
    const commits = Array.isArray(j.commits) ? j.commits : [];
    const preview = PDC.t('gui.session.cleanup_preview', { count: files.length },
      files.length === 1 ? 'Dry run: 1 file changed' : 'Dry run: {count} files changed')
      + (commits.length ? ' \u00b7 ' + commits.length + ' commit(s)' : '');
    // Dry-run preview body (plain DOM: PDC.modal does not take vnodes).
    const body = PDC.h('div', { class: 'wt-cleanup-preview' },
      PDC.h('p', { text: PDC.t('gui.session.cleanup_confirm', { name: wt.name },
        'Remove worktree "' + wt.name + '" and delete its branch?'),
        style: 'margin:0 0 6px' }),
      PDC.h('p', { text: preview, class: 'small-text', style: 'margin:0 0 6px' }),
      files.length ? PDC.h('pre', {
        class: 'wt-preview-files',
        text: files.slice(0, 20).join('\n') + (files.length > 20 ? '\n\u2026' : ''),
      }) : null,
      j.dirty ? PDC.h('p', { class: 'wt-dirty-warn',
        text: PDC.t('gui.session.cleanup_dirty_warn', null,
          'This worktree has uncommitted changes; git may refuse a non-forced removal.') }) : null);
    PDC.modal(PDC.t('gui.session.cleanup', null, 'Clean up') + ': ' + wt.name, body, [
      { label: PDC.t('common.cancel', null, 'Cancel'), noPersona: true, onclick: () => {} },
      { label: PDC.t('gui.session.cleanup', null, 'Clean up'), danger: true, noPersona: true,
        onclick: () => {
          PDC.api(`/api/worktrees/${wtName}/delete`, { force: false, delete_branch: true }).then((res) => {
            if (!res || !res.ok) {
              PDC.toast((res && res.detail) || PDC.t('gui.session.action_error', null, 'Could not update that session.'), true);
              return;
            }
            PDC.toast(PDC.t('gui.session.cleanup_done', null, 'Worktree removed.'));
            loadWorkspaceBadges(true);
            if (S.ui.linkedSessionId) openLinkedDrawer(S.ui.linkedSessionId);
            emit();
          }, () => PDC.toast(PDC.t('gui.session.action_error', null, 'Could not update that session.'), true));
        } },
    ], { narrow: true });
  }, () => PDC.toast(PDC.t('gui.session.action_error', null, 'Could not update that session.'), true));
}

function LinkedDrawer() {
  const d = S.ui.linkedData;
  if (!d || !d.sid) return null;
  const row = d.row || findSessionRow(d.sid);
  const wts = worktreesForSession(row, d.worktrees);
  const cps = checkpointsForSession(row, d.checkpoints);
  const projectCps = cps.length ? [] : (d.checkpoints || []).slice(0, 8);
  const linkedLabel = PDC.t('gui.session.linked_title', null, 'Linked worktrees & checkpoints');
  const nothing = PDC.t('gui.session.no_linked', null, 'Nothing is linked to this session yet.');
  return html`
    <div id="sessLinkedDrawer" class="sess-linked-drawer" role="region"
         aria-label=${linkedLabel}>
      <div class="sess-drawer-head">
        <span class="sess-drawer-title">${linkedLabel}</span>
        <button type="button" class="ghost small sess-drawer-close"
                aria-label=${PDC.t('common.close', null, 'Close')}
                onClick=${closeLinkedDrawer}>\u2715</button>
      </div>
      ${d.loading ? html`<div class="muted small-text">${PDC.t('gui.session.loading', null, 'Loading\u2026')}</div>` : null}
      ${d.error ? html`<div class="note-box err small-text">${d.error}</div>` : null}
      <div class="sess-drawer-sec">
        <b>${PDC.t('gui.session.linked_worktree', null, 'Worktrees')}</b>
        ${wts.length ? wts.map((wt) => html`
          <div class="wt-row" key=${wt.name}>
            <span class="wt-name" title=${wt.path || wt.name}>${wt.name}</span>
            ${wt.branch ? html`<span class="sess-pill">${wt.branch}</span>` : null}
            ${wt.dirty ? html`<span class="attn attn-waiting_permission" title="dirty">dirty</span>` : null}
            <button type="button" class="ghost small wt-cleanup-btn" data-wt-name=${wt.name}
                    onClick=${() => worktreeCleanup(wt)}>${PDC.t('gui.session.cleanup', null, 'Clean up')}</button>
          </div>`)
        : html`<div class="muted small-text">${nothing}</div>`}
      </div>
      <div class="sess-drawer-sec">
        <b>${PDC.t('gui.session.linked_checkpoint', null, 'Checkpoints')}</b>
        ${(cps.length ? cps : projectCps).map((cp) => html`
          <div class="cp-row" key=${cp.id}>
            <span class="ellip" title=${cp.label || cp.id}>${cp.label || cp.id}</span>
            <span class="cp-id">${cp.id}</span>
            <span class="sess-time">${cpStamp(cp)}</span>
          </div>`)}
        ${!cps.length && projectCps.length ? html`
          <div class="muted small-text">${PDC.t('gui.session.no_linked', null, nothing)}</div>` : null}
        ${!cps.length && !projectCps.length ? html`
          <div class="muted small-text">${nothing}</div>` : null}
        <button type="button" class="ghost small sess-cp-open"
                onClick=${() => openCheckpointsDialog()}>${
          PDC.t('gui.session.linked_checkpoint', null, 'Checkpoints')}</button>
      </div>
    </div>`;
}

// ------------------------------------------------- WP-9902 project inbox -----
// The unified Project Inbox lives INSIDE the existing organized workspace
// hierarchy (WP-9705 sidebar, Invariant 7: never a second topbar). It is a
// compact collapsible section between the workspace switcher and the session
// rail, showing scannable Chain-of-Recall summary cards. Full diffs, logs and
// event traces are NEVER fetched eagerly: detail loads strictly on expand via
// GET /api/inbox/detail, and actions (locate / revise one hunk / resume)
// re-read server truth afterwards so a second client stays consistent.
const INBOX_SEVERITY_RANK = { hard_stop: 0, blocking: 1, actionable: 2, info: 3, routine: 4 };

const INBOX_GROUPS = [
  ['blocked', 'gui.inbox.group_blocked', 'Blocked work'],
  ['approvals', 'gui.inbox.group_approvals', 'Pending approvals'],
  ['agents', 'gui.inbox.group_agents', 'Active agents'],
  ['sessions', 'gui.inbox.group_sessions', 'Sessions'],
  ['worktrees', 'gui.inbox.group_worktrees', 'Worktrees'],
  ['notes', 'gui.inbox.group_notes', 'Notes'],
  ['spend', 'gui.inbox.group_spend', 'Spend'],
  ['results', 'gui.inbox.group_results', 'Results'],
];

function inboxT(key, fallback) {
  return PDC.t(key, null, fallback);
}

function inboxUrlFocus() {
  // Multi-client server truth: a second client can deep-link
  // ?requirement=R1&session=S to locate the same failed requirement.
  try {
    const q = new URLSearchParams(
      (typeof location !== 'undefined' && location.search) || '');
    return {
      requirement: String(q.get('requirement') || q.get('req') || '').trim(),
      session: String(q.get('session') || q.get('session_id') || '').trim(),
    };
  } catch (e) { return { requirement: '', session: '' }; }
}

function inboxList(raw) {
  // Accept [] | {items: []} | {count, entries} | scalar; always a plain array.
  if (Array.isArray(raw)) return raw;
  if (raw && typeof raw === 'object') {
    for (const key of ['items', 'entries', 'list', 'rows']) {
      if (Array.isArray(raw[key])) return raw[key];
    }
    if (raw.count !== undefined && !Object.keys(raw).some(
      (k) => ['kind', 'id', 'title', 'summary', 'severity'].includes(k))) {
      return [{ kind: 'count', id: 'count', title: String(raw.count), summary: raw.note || '' }];
    }
    return [raw];
  }
  return raw === undefined || raw === null || raw === '' ? [] : [raw];
}

function inboxEntry(raw, fallbackKind) {
  if (raw === null || raw === undefined || raw === '') return null;
  if (typeof raw !== 'object') {
    return { kind: fallbackKind || 'note', id: String(raw), title: String(raw),
      summary: '', severity: 'info', requirement: '', review_id: '', session_id: '' };
  }
  const kind = String(raw.kind || raw.type || raw.group || fallbackKind || 'note');
  const id = String(raw.id || raw.entry_id || raw.key
    || raw.requirement || raw.requirement_id || raw.review_id
    || raw.session_id || raw.name || raw.path || kind + '-'
    + String(raw.title || raw.summary || '').slice(0, 24) || kind);
  const title = String(raw.title || raw.label || raw.name || raw.path || id || kind);
  const summary = String(raw.summary || raw.detail || raw.reason || raw.snippet || raw.note || '');
  const severity = String(raw.severity || raw.level || raw.priority
    || (raw.blocking ? 'blocking' : '') || 'info').toLowerCase();
  const reqIds = Array.isArray(raw.requirement_ids) ? raw.requirement_ids : [];
  return {
    kind, id, title, summary, severity,
    requirement: String(raw.requirement || raw.requirement_id
      || (reqIds.length ? reqIds[0] : '') || ''),
    review_id: String(raw.review_id || raw.review || ''),
    session_id: String(raw.session_id || raw.session || ''),
    reversible: Array.isArray(raw.reversible_hunks) ? raw.reversible_hunks.length : null,
    claims: Array.isArray(raw.unresolved_claims) ? raw.unresolved_claims
      : (Array.isArray(raw.claims) ? raw.claims : []),
    raw,
  };
}

function normalizeInbox(j) {
  const payload = (j && j.inbox && typeof j.inbox === 'object') ? j.inbox : (j || {});
  // Aliases first (approvals/pending_approvals, agents/active_agents, …) so a
  // variant payload never renders the same collection twice.
  const aliases = {
    blocked: ['blocked', 'blocked_work', 'blocked_work_items'],
    approvals: ['approvals', 'pending_approvals', 'approval'],
    agents: ['agents', 'active_agents', 'running_agents'],
    sessions: ['sessions'],
    worktrees: ['worktrees'],
    notes: ['notes'],
    spend: ['spend', 'spend_summary'],
    results: ['results', 'verification_results'],
  };
  const consumed = new Set();
  const groups = [];
  let total = 0;
  INBOX_GROUPS.forEach(([key, labelKey, fallback]) => {
    let rawList;
    for (const name of aliases[key]) {
      if (payload[name] !== undefined) { rawList = payload[name]; consumed.add(name); break; }
    }
    if (rawList === undefined) return;
    const entries = inboxList(rawList).map((raw) => inboxEntry(raw, key.replace(/s$/, '')))
      .filter(Boolean);
    entries.sort((a, b) => ((INBOX_SEVERITY_RANK[a.severity] ?? 3)
      - (INBOX_SEVERITY_RANK[b.severity] ?? 3)));
    if (!entries.length) return;
    groups.push({ key, label: inboxT(labelKey, fallback), entries });
    total += entries.length;
  });
  // Requirements are a first-class group: compact Chain-of-Recall cards open
  // the requirement detail on demand (diffs / evidence / unresolved claims /
  // reversible hunks) instead of dumping backend metadata into the panel.
  if (Array.isArray(payload.requirements) && payload.requirements.length) {
    const entries = payload.requirements.map((raw) => {
      if (!raw || typeof raw !== 'object') return null;
      const rid = String(raw.requirement_id || raw.id || '');
      const status = String(raw.status || 'pending').toLowerCase();
      const entry = inboxEntry({
        ...raw,
        id: rid || raw.id,
        kind: 'requirement',
        title: raw.title && raw.title !== rid ? rid + ' · ' + raw.title : (rid || raw.title),
        summary: raw.summary || '',
        requirement: rid,
        requirement_id: rid,
        severity: status === 'failed' ? 'blocking'
          : (status === 'verified' ? 'info' : 'actionable'),
      }, 'requirement');
      return entry;
    }).filter(Boolean);
    if (entries.length) {
      groups.push({ key: 'requirements', label: inboxT('gui.inbox.requirements', 'Requirements'), entries });
      total += entries.length;
    }
  }
  // Unknown top-level collections still surface, last, as their own group;
  // backend metadata keys are never rendered as pseudo-cards.
  const META_KEYS = new Set([
    'ok', 'supervision', 'generated_at', 'mode', 'version', 'other',
    'groups', 'hierarchy', 'categories', 'counts', 'total', 'summary', 'items',
    'requirements', 'lazy', 'chain_of_recall', 'pointers', 'side_effects',
    'root', 'group_by', 'folder', 'query', 'detail', 'error',
  ]);
  Object.keys(payload).forEach((key) => {
    if (consumed.has(key) || META_KEYS.has(key)) return;
    const val = payload[key];
    if (!val || typeof val !== 'object') return;
    const list = inboxList(val);
    if (!Array.isArray(list) || !list.length) return;
    const entries = list.map((raw) => inboxEntry(raw, 'note')).filter(Boolean);
    if (!entries.length) return;
    consumed.add(key);
    groups.push({ key, label: key.replace(/_/g, ' '), entries });
    total += entries.length;
  });
  return { groups, total, supervision: (j && j.supervision) || payload.supervision || null };
}

function inboxQueryFilter(entries) {
  const q = String(S.ui.inbox.query || '').trim().toLowerCase();
  if (!q) return entries;
  return entries.filter((e) => (
    e.title + ' ' + e.summary + ' ' + e.requirement + ' ' + e.session_id
  ).toLowerCase().indexOf(q) >= 0);
}

function loadInbox(force) {
  ensureOrgState();
  const ib = S.ui.inbox;
  if (!ib.focusApplied) {
    const focus = inboxUrlFocus();
    ib.focusReq = focus.requirement;
    ib.focusSession = focus.session;
    if (focus.requirement && !ib.query) ib.query = focus.requirement;
    if (focus.requirement || focus.session) ib.open = true;
    ib.focusApplied = true;
  }
  if (ib.loading) return;
  ib.loading = true;
  ib.error = '';
  emit();
  const qs = [];
  if (ib.focusReq) qs.push('requirement=' + encodeURIComponent(ib.focusReq));
  if (ib.focusSession) qs.push('session=' + encodeURIComponent(ib.focusSession));
  PDC.api('/api/inbox' + (qs.length ? '?' + qs.join('&') : '')).then((j) => {
    ib.loading = false;
    if (!j || !j.ok || (j._status && j._status >= 400)) {
      // Missing route / empty backend: degrade honestly, never break the rail.
      ib.error = (j && j.detail) || inboxT('gui.inbox.error', 'Project Inbox is not available right now.');
      ib.groups = [];
      ib.total = 0;
      emit();
      return;
    }
    const norm = normalizeInbox(j);
    ib.groups = norm.groups;
    ib.total = norm.total;
    ib.loaded = true;
    ib.error = '';
    if (norm.supervision) S.ui.inboxSupervision.data = norm.supervision;
    if (!S.ui.inboxSupervision.data) loadSupervision(false);
    emit();
    if (ib.focusReq) autoLocateInboxFocus();
  }, () => {
    ib.loading = false;
    ib.error = inboxT('gui.inbox.error', 'Project Inbox is not available right now.');
    emit();
  });
}

function toggleInboxPanel() {
  ensureOrgState();
  S.ui.inbox.open = !S.ui.inbox.open;
  if (S.ui.inbox.open) {
    if (!S.ui.inbox.loaded) loadInbox();
    loadSupervision(false);
  }
  emit();
}

function inboxCardKey(entry) {
  return entry.kind + ':' + entry.id;
}

function toggleInboxCard(entry) {
  ensureOrgState();
  const ib = S.ui.inbox;
  const key = inboxCardKey(entry);
  ib.expanded[key] = !ib.expanded[key];
  if (ib.expanded[key] && !ib.details[key]) loadInboxDetail(entry);
  emit();
}

function loadInboxDetail(entry) {
  ensureOrgState();
  const ib = S.ui.inbox;
  const key = inboxCardKey(entry);
  const qs = [];
  if (entry.id) qs.push('id=' + encodeURIComponent(entry.id));
  if (entry.kind) qs.push('kind=' + encodeURIComponent(entry.kind));
  if (entry.requirement) qs.push('requirement=' + encodeURIComponent(entry.requirement));
  if (entry.review_id) qs.push('review_id=' + encodeURIComponent(entry.review_id));
  if (entry.session_id) qs.push('session=' + encodeURIComponent(entry.session_id));
  ib.details[key] = { loading: true, data: null, error: '' };
  emit();
  PDC.api('/api/inbox/detail' + (qs.length ? '?' + qs.join('&') : '')).then((j) => {
    const cur = S.ui.inbox.details[key] || {};
    cur.loading = false;
    if (!j || !j.ok || (j._status && j._status >= 400)) {
      cur.error = (j && j.detail) || inboxT('gui.inbox.detail_error', 'Could not load the details for this item.');
      cur.data = null;
    } else {
      cur.data = (j.detail && typeof j.detail === 'object') ? j.detail : j;
      cur.error = '';
    }
    S.ui.inbox.details[key] = cur;
    emit();
  }, () => {
    const cur = S.ui.inbox.details[key] || {};
    cur.loading = false;
    cur.error = inboxT('gui.inbox.detail_error', 'Could not load the details for this item.');
    S.ui.inbox.details[key] = cur;
    emit();
  });
}

function inboxPost(path, body, done) {
  ensureOrgState();
  const ib = S.ui.inbox;
  const key = body.__key || '';
  if (key) ib.busy[key] = true;
  emit();
  delete body.__key;
  return PDC.api(path, body).then((j) => {
    if (key) delete ib.busy[key];
    if (!j || !j.ok || (j._status && j._status >= 400)) {
      PDC.toast((j && (j.detail || j.error)) || inboxT('gui.inbox.action_error', 'The inbox action failed.'), true);
    } else if (typeof done === 'function') done(j);
    // Multi-client server truth: refresh from the backend after any mutation.
    loadInbox(true);
    emit();
    return j;
  }, () => {
    if (key) delete ib.busy[key];
    PDC.toast(inboxT('gui.inbox.action_error', 'The inbox action failed.'), true);
    emit();
    return null;
  });
}

function locateInboxRequirement(entry) {
  const req = String(entry.requirement || entry.id || '');
  if (!req) return;
  ensureOrgState();
  S.ui.inbox.focusReq = req;
  inboxPost('/api/inbox/requirement/locate', {
    __key: inboxCardKey(entry) + ':locate',
    requirement: req,
    session_id: entry.session_id || S.ui.inbox.focusSession || '',
  }, (j) => {
    const where = (j && (j.session_id || (j.located && j.located.session_id))) || '';
    PDC.toast(inboxT('gui.inbox.located', 'Requirement {req} located.')
      .replace('{req}', req) + (where ? ' (' + where + ')' : ''));
  });
}

function autoLocateInboxFocus() {
  // A ?requirement= deep-link locates the failed requirement exactly once:
  // afterwards the focus is cleared so refreshes never re-fire the locate.
  const ib = S.ui.inbox;
  const req = String(ib.focusReq || '').trim();
  if (!req || ib.busy['__focus__']) return;
  ib.focusReq = '';
  const hit = (() => {
    for (const g of ib.groups) {
      for (const e of g.entries) {
        if (String(e.requirement) === req || String(e.id) === req) return e;
      }
    }
    return null;
  })();
  ib.busy['__focus__'] = true;
  const finish = () => { delete ib.busy['__focus__']; emit(); };
  inboxPost('/api/inbox/requirement/locate', {
    requirement: req,
    session_id: ib.focusSession || (hit ? hit.session_id : ''),
  }, (j) => {
    const where = (j && (j.session_id || (j.located && j.located.session_id))) || '';
    PDC.toast(inboxT('gui.inbox.located', 'Requirement {req} located.')
      .replace('{req}', req) + (where ? ' (' + where + ')' : ''));
  }).then(finish, finish);
}

function reviseInboxHunk(entry, hunk) {
  const rel = String(hunk.rel || hunk.path || hunk.file || '');
  const hunkIndex = Number(hunk.hunk_index !== undefined ? hunk.hunk_index
    : (hunk.index !== undefined ? hunk.index : 0));
  const current = String(hunk.after !== undefined ? hunk.after
    : (hunk.replacement !== undefined ? hunk.replacement : hunk.base || ''));
  PDC.prompt(inboxT('gui.inbox.revise_prompt', 'Replacement text for this hunk'), current)
    .then((replacement) => {
      if (replacement === null || replacement === current) return;
      const payload = {
        __key: inboxCardKey(entry) + ':' + rel + ':' + hunkIndex,
        review_id: entry.review_id || hunk.review_id || '',
        requirement_id: entry.requirement || hunk.requirement_id || '',
        requirement: entry.requirement || hunk.requirement_id || '',
        rel: rel, hunk_index: hunkIndex,
        replacement: replacement, after: replacement,
      };
      inboxPost('/api/inbox/hunk/revise', payload, () => {
        PDC.toast(inboxT('gui.inbox.revised', 'Hunk revision requested.'));
        const key = inboxCardKey(entry);
        if (S.ui.inbox.expanded[key]) loadInboxDetail(entry);
      });
    });
}

function resumeInboxEntry(entry) {
  inboxPost('/api/inbox/resume', {
    __key: inboxCardKey(entry) + ':resume',
    session_id: entry.session_id || S.ui.inbox.focusSession || '',
    requirement: entry.requirement || '',
  }, () => {
    PDC.toast(inboxT('gui.inbox.resumed', 'Resume requested.'));
  });
}

// --------------------------------------- supervision (observe / promote) -----
function loadSupervision(force) {
  ensureOrgState();
  const sv = S.ui.inboxSupervision;
  if (sv.loading || (sv.data && !force)) return;
  sv.loading = true;
  sv.error = '';
  emit();
  PDC.api('/api/supervision/status').then((j) => {
    sv.loading = false;
    if (j && j.ok && !j.error) {
      sv.data = (j.supervision && typeof j.supervision === 'object')
        ? j.supervision : j;
      sv.error = '';
    } else {
      sv.data = sv.data || null;
      sv.error = (j && j.detail) || inboxT('gui.inbox.supervision_unavailable',
        'Supervision status is not available yet.');
    }
    emit();
  }, () => {
    sv.loading = false;
    sv.error = inboxT('gui.inbox.supervision_unavailable',
      'Supervision status is not available yet.');
    emit();
  });
}

function promoteSupervision() {
  ensureOrgState();
  const sv = S.ui.inboxSupervision;
  const msg = inboxT('gui.inbox.promote_confirm',
    'Promote supervision from observe to active? Logged background triggers will start executing with real side effects.');
  PDC.confirm(msg, inboxT('gui.inbox.promote', 'Promote to active'), true).then((ok) => {
    if (!ok) return;
    sv.promoting = true;
    emit();
    PDC.api('/api/supervision/promote', { confirm: true }).then((j) => {
      sv.promoting = false;
      if (!j || !j.ok) {
        PDC.toast((j && (j.detail || j.error))
          || inboxT('gui.inbox.promote_error', 'Could not promote supervision.'), true);
      } else {
        PDC.toast(inboxT('gui.inbox.promoted', 'Supervision promoted to active.'));
        if (j.supervision) sv.data = j.supervision;
        else sv.data = null;
        loadSupervision(true);
      }
      emit();
    }, () => {
      sv.promoting = false;
      PDC.toast(inboxT('gui.inbox.promote_error', 'Could not promote supervision.'), true);
      emit();
    });
  });
}

function supervisionModeLabel(mode) {
  const m = String(mode || 'observe').toLowerCase();
  return m === 'active'
    ? inboxT('gui.inbox.mode_active', 'active')
    : inboxT('gui.inbox.mode_observe', 'observe');
}

function actionableObserveEntries(log) {
  // Silence by default: routine progress entries never render. Only an
  // actionable result, a blocking judgment call or a hard stop surfaces here.
  const list = Array.isArray(log) ? log : [];
  return list.filter((e) => {
    if (!e || typeof e !== 'object') return false;
    const sev = String(e.severity || e.level || '').toLowerCase();
    if (['hard_stop', 'hard-stop', 'blocking', 'actionable'].includes(sev)) return true;
    return !!(e.actionable || e.blocking || e.hard_stop);
  });
}

function InboxDetailSection({ entry }) {
  const ib = S.ui.inbox;
  const key = inboxCardKey(entry);
  const d = ib.details[key];
  if (!ib.expanded[key]) return null;
  if (!d) return null;
  const t = inboxT;
  if (d.loading) return html`<div class="inbox-detail muted small-text">${t('gui.inbox.loading', 'Loading…')}</div>`;
  if (d.error) return html`<div class="inbox-detail note-box err small-text">${d.error}</div>`;
  const data = d.data || {};
  const diffs = Array.isArray(data.diffs) && data.diffs.length ? data.diffs
    : (Array.isArray(data.requirement_diffs) && data.requirement_diffs.length
      ? data.requirement_diffs : (Array.isArray(data.files) ? data.files : []));
  const evidence = Array.isArray(data.evidence) ? data.evidence
    : (Array.isArray(data.verification_evidence) ? data.verification_evidence : []);
  const claims = Array.isArray(data.unresolved_claims) ? data.unresolved_claims
    : (Array.isArray(data.claims) ? data.claims : entry.claims || []);
  return html`
    <div class="inbox-detail">
      ${evidence.length ? html`
        <div class="inbox-detail-sec">
          <span class="inbox-detail-label">${t('gui.inbox.evidence', 'Verification evidence')}</span>
          ${evidence.slice(0, 6).map((ev, i) => html`
            <div class="inbox-evidence" key=${i}>${typeof ev === 'string' ? ev
              : String((ev && (ev.summary || ev.label || ev.id)) || JSON.stringify(ev).slice(0, 120))}</div>`)}
        </div>` : null}
      ${claims.length ? html`
        <div class="inbox-detail-sec">
          <span class="inbox-detail-label">${t('gui.inbox.claims', 'Unresolved claims')}</span>
          ${claims.slice(0, 6).map((c, i) => html`
            <div class="inbox-claim" key=${i}>${typeof c === 'string' ? c
              : String((c && (c.text || c.summary || c.claim)) || JSON.stringify(c).slice(0, 120))}</div>`)}
        </div>` : null}
      ${diffs.length ? diffs.map((diff, di) => {
        const req = String(diff.requirement || diff.requirement_id || entry.requirement || '');
        const diffRel = String(diff.rel || diff.path || diff.file || '');
        const topHunks = Array.isArray(data.hunks) ? data.hunks : [];
        const hunks = Array.isArray(diff.hunks) && diff.hunks.length
          ? diff.hunks
          : topHunks.filter((h) => !h || !diffRel || String(h.rel || h.path || h.file || '') === diffRel);
        return html`
          <div class="inbox-diff" key=${di}>
            <div class="inbox-diff-head">
              <span class="inbox-diff-req">${req || diffRel || t('gui.inbox.diff', 'Diff')}</span>
              <button type="button" class="ghost small inbox-locate-btn"
                      disabled=${ib.busy[key + ':locate']}
                      onClick=${() => locateInboxRequirement({ ...entry, requirement: req })}>${
                t('gui.inbox.locate', 'Locate')}</button>
            </div>
            ${hunks.length ? hunks.map((hk, hi) => {
              const rel = String(hk.rel || hk.path || hk.file || diffRel || '');
              const idx = Number(hk.hunk_index !== undefined ? hk.hunk_index
                : (hk.index !== undefined ? hk.index : hi));
              return html`
                <div class="inbox-hunk" key=${hi}>
                  <span class="inbox-hunk-rel" title=${rel}>${rel} #${idx}</span>
                  <span class="inbox-hunk-base mono">${String(hk.base || hk.summary
                    || (hk.a_start !== undefined ? '@@ a' + hk.a_start + ' → b' + (hk.b_start !== undefined ? hk.b_start : 0) : '')).slice(0, 90)}</span>
                  <button type="button" class="ghost small inbox-revise-btn"
                          data-requirement=${req} data-hunk-index=${idx}
                          disabled=${!!ib.busy[key + ':' + rel + ':' + idx]}
                          onClick=${() => reviseInboxHunk({ ...entry, requirement: req }, hk)}>${
                    t('gui.inbox.revise', 'Revise')}</button>
                </div>`;
            }) : html`<div class="muted small-text">${t('gui.inbox.no_hunks', 'No hunks listed.')}</div>`}
          </div>`;
      }) : null}
      ${!diffs.length && !evidence.length && !claims.length && data.text
        ? html`<pre class="inbox-detail-text">${String(data.text).slice(0, 600)}</pre>` : null}
    </div>`;
}

function InboxCard({ entry }) {
  const t = inboxT;
  const ib = S.ui.inbox;
  const key = inboxCardKey(entry);
  const open = !!ib.expanded[key];
  const sevCls = ['hard_stop', 'blocking', 'actionable'].includes(entry.severity)
    ? ' inbox-' + entry.severity : '';
  const canResume = !!(entry.session_id || entry.kind === 'sessions');
  return html`
    <div class=${'inbox-card' + sevCls} key=${key} data-inbox-kind=${entry.kind} data-inbox-id=${entry.id}>
      <button type="button" class="inbox-card-head" aria-expanded=${open ? 'true' : 'false'}
              title=${t('gui.inbox.detail_title', 'Expand to load details on demand')}
              onClick=${() => toggleInboxCard(entry)}>
        <span class="sess-caret" aria-hidden="true">${open ? '▾' : '▸'}</span>
        <span class="inbox-card-title">${entry.title}</span>
        ${entry.requirement ? html`<span class="sess-pill">${entry.requirement}</span>` : null}
        ${['hard_stop', 'blocking'].includes(entry.severity)
          ? html`<span class=${'attn attn-' + entry.severity}>${entry.severity}</span>` : null}
      </button>
      ${entry.summary ? html`<div class="inbox-card-summary muted small-text">${entry.summary}</div>` : null}
      ${open ? html`
        <div class="inbox-card-actions">
          ${entry.requirement ? html`
            <button type="button" class="ghost small" disabled=${!!ib.busy[key + ':locate']}
                    onClick=${() => locateInboxRequirement(entry)}>${t('gui.inbox.locate', 'Locate')}</button>` : null}
          ${canResume ? html`
            <button type="button" class="ghost small" disabled=${!!ib.busy[key + ':resume']}
                    onClick=${() => resumeInboxEntry(entry)}>${t('gui.inbox.resume', 'Resume')}</button>` : null}
        </div>
        <${InboxDetailSection} entry=${entry} />` : null}
    </div>`;
}

function SupervisionSection() {
  const t = inboxT;
  ensureOrgState();
  const sv = S.ui.inboxSupervision;
  const data = sv.data;
  const mode = data ? String(data.mode || 'observe') : '';
  const log = data ? actionableObserveEntries(data.observe_log || data.proposed || data.log) : [];
  return html`
    <div class="inbox-supervision" id="inboxSupervision">
      <div class="inbox-supervision-head">
        <b>${t('gui.inbox.supervision', 'Supervision')}</b>
        ${data ? html`<span class=${'sess-pill inbox-mode-' + String(mode).toLowerCase()}>${
          t('gui.inbox.mode', 'Mode') + ': ' + supervisionModeLabel(mode)}</span>` : null}
        <button type="button" class="ghost small inbox-supervision-refresh"
                onClick=${() => loadSupervision(true)}>↻</button>
      </div>
      ${sv.loading && !data ? html`<div class="muted small-text">${t('gui.inbox.loading', 'Loading…')}</div>` : null}
      ${sv.error ? html`<div class="muted small-text">${sv.error}</div>` : null}
      ${data && String(mode).toLowerCase() !== 'active' ? html`
        <div class="muted small-text inbox-observe-note">${
          t('gui.inbox.observe_note', 'Observe mode: logged triggers have zero side effects until promoted.')}</div>` : null}
      ${log.length ? html`
        <div class="inbox-observe-log">
          ${log.slice(0, 6).map((e, i) => html`
            <div class="inbox-observe-row" key=${i}>
              <span class=${'attn attn-' + (String(e.severity || 'actionable').replace('-', '_'))}>${
                String(e.severity || e.level || 'actionable')}</span>
              <span class="inbox-observe-text">${String(e.text || e.summary || e.trigger || e.action || JSON.stringify(e).slice(0, 100))}</span>
            </div>`)}
        </div>` : null}
      ${data && String(mode).toLowerCase() !== 'active' ? html`
        <button type="button" class="small inbox-promote-btn"
                disabled=${sv.promoting}
                onClick=${promoteSupervision}>${t('gui.inbox.promote', 'Promote to active')}</button>` : null}
    </div>`;
}

function ProjectInboxPanel() {
  const t = inboxT;
  ensureOrgState();
  const ib = S.ui.inbox;
  const groups = ib.groups.map((g) => ({
    ...g,
    entries: inboxQueryFilter(g.entries),
  })).filter((g) => g.entries.length);
  const shown = groups.reduce((n, g) => n + g.entries.length, 0);
  const attention = ib.groups.reduce((n, g) => n + g.entries.filter(
    (e) => ['hard_stop', 'blocking', 'actionable'].includes(e.severity)).length, 0);
  return html`
    <section class="inbox-panel" id="projectInbox" role="group"
             aria-label=${t('gui.inbox.title', 'Project Inbox')}>
      <button type="button" class="inbox-head" id="projectInboxHead"
              aria-expanded=${ib.open ? 'true' : 'false'} aria-controls="projectInboxBody"
              title=${t('gui.inbox.title_hint', 'Unified inbox: blocked work, approvals, agents, spend and results')}
              onClick=${toggleInboxPanel}>
        <span class="sess-caret" aria-hidden="true">${ib.open ? '▾' : '▸'}</span>
        <span class="sess-group-title">${t('gui.inbox.title', 'Project Inbox')}</span>
        ${attention ? html`<span class="inbox-count inbox-count-attn">${attention}</span>` : null}
      </button>
      ${ib.open ? html`
        <div class="inbox-body" id="projectInboxBody">
          <div class="row inbox-toolbar" style="gap:6px">
            <input type="search" class="inbox-filter grow" id="inboxFilter"
                   value=${ib.query}
                   placeholder=${t('gui.inbox.filter_ph', 'Filter by requirement or session')}
                   aria-label=${t('gui.inbox.filter', 'Inbox filter')}
                   onInput=${(e) => { S.ui.inbox.query = e.target.value; emit(); }} />
            <button type="button" class="ghost small" id="inboxRefresh"
                    disabled=${ib.loading}
                    onClick=${() => loadInbox(true)}>${t('gui.inbox.refresh', 'Refresh')}</button>
          </div>
          <${SupervisionSection} />
          ${ib.loading && !ib.groups.length ? html`
            <div class="muted small-text">${t('gui.inbox.loading', 'Loading…')}</div>` : null}
          ${ib.error ? html`
            <div class="note-box err small-text row" style="gap:8px;align-items:center">
              <span class="grow">${ib.error}</span>
              <button class="small" onClick=${() => loadInbox(true)}>${
                t('gui.retry', PDC.lang === 'es' ? 'Reintentar' : 'Retry')}</button>
            </div>` : null}
          ${!ib.loading && !ib.error && !groups.length ? html`
            <div class="muted small-text">${t('gui.inbox.empty', 'Nothing needs attention right now.')}</div>` : null}
          ${groups.map((g) => html`
            <div class="inbox-group" key=${g.key} data-inbox-group=${g.key}>
              <div class="inbox-group-head">
                <span class="inbox-group-title">${g.label}</span>
                <span class="sess-group-count">${g.entries.length}</span>
              </div>
              ${g.entries.map((e) => html`<${InboxCard} entry=${e} />`)}
            </div>`)}
        </div>` : null}
    </section>`;
}

// ------------------------------------------------------------- row & rail ----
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

// The attention state: live status first, but a non-idle persisted badge
// (status_badge / attention_state) wins over a bare 'idle' status.
function sessionAttentionState(row) {
  for (const key of ['status', 'attention_state', 'status_badge']) {
    const v = String((row && row[key]) || '').trim().toLowerCase();
    if (v && v !== 'idle') return v;
  }
  return String((row && row.status) || '').trim().toLowerCase();
}

function sessionAttnBadge(row) {
  const state = sessionAttentionState(row);
  const label = ATTN_LABELS[state];
  if (!label) return null;
  return html`<span class=${'attn sess-attn attn-' + state} title=${state}>${label}</span>`;
}

function sessionModelBadge(row) {
  const model = String(row.model || row.subagent_model || '').trim();
  const profile = String(row.profile || '').trim();
  if (model && profile && profile !== model) return profile + '/' + model;
  return model || profile;
}

function folderOf(row) {
  return String((row && (row.folder_name || row.folder)) || '').trim();
}

function folderOptions(row) {
  const names = new Set(S.ui.sessionFolderRows || []);
  const cur = folderOf(row);
  if (cur) names.add(cur);
  return Array.from(names).sort((a, b) => a.localeCompare(b));
}

function onSessionListKeyDown(e) {
  if (e.key !== 'ArrowDown' && e.key !== 'ArrowUp') return;
  const container = e.currentTarget;
  if (!container || !container.querySelectorAll) return;
  const stops = Array.prototype.slice.call(container.querySelectorAll('.sess-row-main'))
    .filter((el) => el.offsetParent !== null);
  if (!stops.length) return;
  const idx = stops.indexOf(document.activeElement);
  if (idx < 0) return;
  e.preventDefault();
  const delta = e.key === 'ArrowDown' ? 1 : -1;
  const target = stops[(idx + delta + stops.length) % stops.length];
  try { target.focus({ preventScroll: false }); } catch (err) { target.focus(); }
}

// Nested child rows render their own children recursively so deep parent
// chains (P > C > D > ...) show every generation; `depth` keeps the recursion
// bounded and drives the nesting indent class.
const MAX_CHILD_NESTING_DEPTH = 12;

function renderChildRow(row, depth, childrenByParent) {
  const st = sessionStatusMeta(row.status);
  const isSub = !!row.is_subagent;
  const level = Math.max(0, Math.min(Number(depth) || 0, MAX_CHILD_NESTING_DEPTH));
  const kids = (childrenByParent && childrenByParent[row.session_id]) || [];
  const kidRows = (level < MAX_CHILD_NESTING_DEPTH && kids.length)
    ? kids.map((c) => renderChildRow(c, level + 1, childrenByParent))
    : [];
  return html`
    <div key=${row.session_id}
         class=${'sess-row sess-child' + (isSub ? ' is-subagent' : ' sess-fork')
           + (row.archived ? ' archived' : '') + (level ? ' sess-depth-' + level : '')}
         role="listitem" data-parent-id=${row.parent_session_id}
         data-session-id=${row.session_id}
         data-nesting-depth=${level}>
      <div class="sess-row-main" role="button" tabIndex="0"
           title=${PDC.t('gui.session.open_title', null, 'Open this session in the chat')
                  + '\n' + PDC.t('gui.session.rename_dblclick', null, 'Double-click to rename')}
           onClick=${(e) => { if (e && e.detail > 1) return; sessionOpen(row); }}
           onDblClick=${(e) => {
             if (e && e.target && e.target.closest &&
                 e.target.closest('button, input, select')) return;
             startSessionRename(row);
           }}
           onKeyDown=${(e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); sessionOpen(row); } }}>
        <div class="sess-row-title">
          <span class=${'sess-status ' + st.cls} title=${st.label} aria-label=${st.label}>${st.glyph}</span>
          ${isSub ? html`<span class="sess-pill sess-pill-sub">${PDC.t('gui.session.subagent_pill', null, 'subagent')}</span>` : null}
          ${row.subagent_role ? html`<span class="sess-pill sess-pill-role">${row.subagent_role}</span>` : null}
          ${sessionModelBadge(row) ? html`<span class="sess-pill sess-pill-model">${sessionModelBadge(row)}</span>` : null}
          ${row.archived ? html`<span class="sess-pill">${PDC.t('gui.session.archived_pill', null, 'archived')}</span>` : null}
          <span class="sess-row-name">${row.title || row.session_id}</span>
          <span class="sess-pill sess-turns">${PDC.t('gui.session.turn_count', { count: Number(row.turn_count || 0) }, String(Number(row.turn_count || 0)))}</span>
        </div>
        ${row.snippet ? html`<div class="sess-snippet">${row.snippet}</div>` : null}
      </div>
      <div class="sess-row-actions">
        <button class="ghost small" onClick=${() => sessionOpen(row)}>${PDC.t('gui.session.open', null, 'Open')}</button>
        <button class="ghost small" onClick=${() => sessionExport(row, 'md')}>${PDC.t('gui.session.export', null, 'Export')}</button>
        <button class="ghost small danger" onClick=${() => sessionDelete(row)}>${PDC.t('gui.session.delete', null, 'Delete')}</button>
      </div>
      ${kidRows.length ? html`
        <div class="sess-children" data-parent-id=${row.session_id} role="list">
          ${kidRows}
        </div>` : null}
    </div>`;
}

function renderSessionRow(row, children, childrenByParent) {
  ensureOrgState();
  const sid = String(row.session_id);
  const st = sessionStatusMeta(row.status);
  const tsLabel = formatSessionTime(row.updated_at || row.created_at);
  const model = sessionModelBadge(row);
  const folder = folderOf(row);
  const tags = Array.isArray(row.tags) ? row.tags : [];
  const attn = sessionAttnBadge(row);
  const turnCount = Number(row.turn_count || 0);
  const forkReason = forkSessionReason(row);
  const active = !!(S.status && S.status.active_thread_store_id === sid);
  const selected = S.ui.sessionSelection.has(sid);
  const renaming = S.ui.renamingSession === sid;
  const kids = Array.isArray(children) ? children : [];
  const kidsOpen = kids.length > 0 && isSubagentsExpanded(sid);
  const orphan = !!row.is_subagent;
  const rowMain = html`
    <div class="sess-row-main" role="button" tabIndex="0"
         aria-current=${active ? 'true' : null}
         title=${PDC.t('gui.session.open_title', null, 'Open this session in the chat')
                + '\n' + PDC.t('gui.session.rename_dblclick', null, 'Double-click to rename')}
         onClick=${(e) => { if (e && e.detail > 1) return; sessionOpen(row); }}
         onDblClick=${(e) => {
           if (e && e.target && e.target.closest &&
               e.target.closest('button, input, select, .sess-tag-remove')) return;
           startSessionRename(row);
         }}
         onKeyDown=${(e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); sessionOpen(row); } }}>
      <div class="sess-row-title">
        <span class=${'sess-status ' + st.cls} title=${st.label} aria-label=${st.label}>${st.glyph}</span>
        ${row.pinned ? html`<span class="sess-pill">${PDC.t('gui.session.groups_pinned', null, 'Pinned')}</span>` : null}
        <span class="sess-row-name">${row.title || sid}</span>
        ${attn}
        ${folder ? html`<span class="sess-pill sess-pill-folder">${folder}</span>` : null}
        ${row.archived ? html`<span class="sess-pill">${PDC.t('gui.session.archived_pill', null, 'archived')}</span>` : null}
      </div>
      <div class="sess-row-meta">
        ${model ? html`<span class="sess-pill sess-pill-model" title=${model}>${model}</span>` : null}
        ${row.git_branch ? html`<span class="sess-pill sess-branch-badge"
                title=${PDC.t('gui.session.branch', null, 'Branch') + ': ' + row.git_branch}>${row.git_branch}</span>` : null}
        ${tags.map((tg) => html`
          <span class="sess-tag-chip" key=${tg}>
            <span class="sess-tag-name">${tg}</span>
            <button type="button" class="sess-tag-remove" data-session-id=${sid} data-tag=${tg}
                    aria-label=${PDC.t('gui.session.tag_remove', { tag: tg }, 'Remove tag {tag}')}
                    title=${PDC.t('gui.session.tag_remove', { tag: tg }, 'Remove tag {tag}')}
                    onClick=${() => sessionRemoveTag(row, tg)}>\u00d7</button>
          </span>`)}
        <span class="sess-pill sess-turns" title=${PDC.t('gui.session.turn_count', { count: turnCount }, String(turnCount))}>${
          PDC.t('gui.session.turn_count', { count: turnCount }, String(turnCount))}</span>
        ${tsLabel ? html`<span class="sess-time"
                title=${PDC.t('gui.session.updated', null, 'Updated') + ' ' + tsLabel}>${tsLabel}</span>` : null}
      </div>
      ${row.snippet ? html`<div class="sess-snippet">${row.snippet}</div>` : null}
    </div>`;
  const rowActions = html`
    <div class="sess-row-actions" aria-label=${PDC.t('gui.session.actions', null, 'Session actions')}>
      <button class="ghost small" onClick=${() => sessionOpen(row)}>${PDC.t('gui.session.open', null, 'Open')}</button>
      <button class="ghost small" disabled=${!!forkReason}
              title=${forkReason || PDC.t('gui.session.fork', null, 'Fork')}
              onClick=${() => sessionFork(row)}>${PDC.t('gui.session.fork', null, 'Fork')}</button>
      <button class="ghost small" onClick=${() => sessionExport(row, 'md')}>${PDC.t('gui.session.export', null, 'Export')}</button>
      <button class="ghost small sess-act-pin" aria-pressed=${row.pinned ? 'true' : 'false'}
              onClick=${() => postSessionKind(row, 'pin', { pinned: !row.pinned })}>${
        row.pinned ? PDC.t('gui.session.unpin', null, 'Unpin') : PDC.t('gui.session.pin', null, 'Pin')}</button>
      <button class="ghost small sess-act-archive" onClick=${() => postSessionKind(row, 'archive', { archived: !row.archived })}>${
        row.archived ? PDC.t('gui.session.unarchive', null, 'Unarchive') : PDC.t('gui.session.archive', null, 'Archive')}</button>
      <button class="ghost small sess-act-rename" onClick=${() => startSessionRename(row)}>${
        PDC.t('gui.session.rename', null, 'Rename')}</button>
      <button class="ghost small danger" onClick=${() => sessionDelete(row)}>${PDC.t('gui.session.delete', null, 'Delete')}</button>
      <button type="button" class="ghost small sess-linked-btn" data-linked-session=${sid}
              aria-expanded=${S.ui.linkedSessionId === sid ? 'true' : 'false'}
              title=${PDC.t('gui.session.linked_title', null, 'Linked worktrees & checkpoints')}
              onClick=${() => toggleLinkedDrawer(sid)}>\u2194</button>
    </div>`;
  const orgLine = html`
    <div class="sess-row-org">
      ${renaming ? html`
        <input type="text" class="sess-rename-input" data-session-id=${sid} value=${S.ui.sessionRenameDraft}
               aria-label=${PDC.t('gui.session.rename', null, 'Rename')}
               onInput=${(e) => { S.ui.sessionRenameDraft = e.target.value; emit(); }}
               onKeyDown=${(e) => {
                 if (e.key === 'Enter') { e.preventDefault(); saveSessionRename(row); }
                 if (e.key === 'Escape') cancelSessionRename();
               }} />
        <button type="button" class="small sess-rename-save" onClick=${() => saveSessionRename(row)}>${
          PDC.t('gui.session.save', null, 'Save')}</button>
        <button type="button" class="ghost small" onClick=${() => cancelSessionRename()}>${
          PDC.t('gui.session.cancel', null, 'Cancel')}</button>` : null}
      <select class="sess-folder-select" data-session-id=${sid}
              aria-label=${PDC.t('gui.session.move_folder', null, 'Move to folder')}
              onChange=${(e) => sessionSetFolder(row, e.target.value)}>
        <option value="">${PDC.t('gui.session.unfiled', null, 'Unfiled')}</option>
        ${folderOptions(row).map((name) => html`
          <option key=${name} value=${name} selected=${name === folder}>${name}</option>`)}
      </select>
      <button type="button" class="ghost small sess-folder-new"
              title=${PDC.t('gui.session.folder_new', null, 'New folder')}
              onClick=${() => sessionCreateFolder()}>+</button>
      <input type="text" class="sess-tag-input" data-session-id=${sid}
             value=${S.ui.sessionTagDrafts[sid] || ''}
             placeholder=${PDC.t('gui.session.tag_add', null, 'Add tag')}
             aria-label=${PDC.t('gui.session.tag_add', null, 'Add tag')}
             onInput=${(e) => { S.ui.sessionTagDrafts[sid] = e.target.value; emit(); }}
             onKeyDown=${(e) => { if (e.key === 'Enter') { e.preventDefault(); sessionAddTag(row, e.target.value); } }} />
      <button type="button" class="ghost small sess-tag-add" onClick=${() => sessionAddTag(row, S.ui.sessionTagDrafts[sid])}>${
        PDC.t('gui.session.tag_add', null, 'Add tag')}</button>
    </div>`;
  const inner = html`
    ${orphan ? null : html`
      <input type="checkbox" class="sess-select" data-session-id=${sid}
             aria-label=${PDC.t('gui.session.select_session', null, 'Select session')}
             checked=${selected}
             onChange=${(e) => toggleSessionSelect(sid, e.target.checked)} />`}
    ${rowMain}
    ${rowActions}
    ${orgLine}`;
  const rowEl = html`
    <div key=${sid}
         class=${'sess-row' + (orphan ? ' is-subagent is-orphan' : '')
           + (row.archived ? ' archived' : '')}
         role="listitem" data-session-id=${sid}>
      ${inner}
    </div>`;
  if (!kids.length) return rowEl;
  return html`
    <div key=${sid} class="sess-group" data-parent-id=${sid}>
      ${rowEl}
      <div class="sess-sub-bar">
        <button type="button"
                class="ghost small sess-sub-toggle"
                aria-expanded=${kidsOpen ? 'true' : 'false'}
                data-parent-id=${sid}
                onClick=${() => toggleSubagentsExpanded(sid)}>
          ${'\u21b3 ' + PDC.t('gui.session.subagents_count', { count: kids.length },
            kids.length === 1 ? '1 subagent' : (kids.length + ' subagents'))}
        </button>
      </div>
      ${kidsOpen ? html`
        <div class="sess-children" data-parent-id=${sid}>
          ${kids.map((c) => renderChildRow(c, 0, childrenByParent))}
        </div>` : null}
    </div>`;
}

function sessionSection(opts) {
  const bodyId = opts.id + '-rows';
  const headId = opts.id + '-head';
  return html`
    <section key=${opts.id} class="sess-section" role="group"
             data-session-group=${opts.groupKey}
             data-folder=${opts.dataFolder === undefined ? null : opts.dataFolder}
             aria-labelledby=${headId}>
      <button type="button" class="sess-group-head" id=${headId}
              aria-expanded=${opts.open ? 'true' : 'false'} aria-controls=${bodyId}
              title=${opts.title || ''}
              onClick=${opts.onToggle}>
        <span class="sess-caret" aria-hidden="true">${opts.open ? '\u25be' : '\u25b8'}</span>
        <span class="sess-group-title">${opts.label}</span>
        <span class="sess-group-count">${opts.rows.length}</span>
      </button>
      ${opts.open ? html`
        <div class="sess-rows" id=${bodyId} role="list">
          ${opts.rows.map(opts.renderRow)}
        </div>` : null}
    </section>`;
}

function SessionsSidebar() {
  ensureOrgState();
  const query = S.ui.sessionQuery || '';
  const searching = !!query.trim();
  const arch = archivedFilter();
  const rows = searching ? (S.ui.sessionHits || []) : (S.ui.sessionRecent || []);
  const groups = groupSessionRows(rows);
  const loading = searching ? !!S.ui.sessionSearchLoading : !!S.ui.sessionLoading;
  const err = searching ? (S.ui.sessionSearchError || '') : (S.ui.sessionError || '');
  const hasMore = searching ? !!S.ui.sessionSearchHasMore : !!S.ui.sessionHasMore;
  const total = searching ? Number(S.ui.sessionSearchTotal || rows.length) : Number(S.ui.sessionTotal || rows.length);
  const emptyText = searching
    ? PDC.t('gui.session.no_hits', null, 'No matching sessions.')
    : arch === 'only'
      ? PDC.t('gui.session.no_archived', null, PDC.lang === 'es' ? 'No hay sesiones archivadas.' : 'No archived sessions.')
      : PDC.t('gui.session.none', null, 'No saved sessions yet.');
  const renderTop = (row) => renderSessionRow(row,
    groups.childrenByParent[row.session_id] || [], groups.childrenByParent);
  const hasFolderSections = groups.folders.length > 0;
  const sections = [];
  if (groups.pinned.length) {
    sections.push(sessionSection({
      id: 'sessGrpPinned', groupKey: 'pinned', label: PDC.t('gui.session.groups_pinned', null, 'Pinned'),
      rows: groups.pinned, open: !!S.ui.sessionGroupsOpen.pinned,
      onToggle: () => toggleSessionSection('pinned'), renderRow: renderTop,
    }));
  }
  groups.folders.forEach((f) => {
    sections.push(sessionSection({
      id: 'sessGrpFolder-' + encodeURIComponent(f.name), groupKey: 'folders', dataFolder: f.name,
      label: f.name, rows: f.rows,
      open: S.ui.sessionFolderOpen[f.name] !== false,
      onToggle: () => toggleSessionSection('folders', f.name), renderRow: renderTop,
    }));
  });
  if (groups.active.length) {
    sections.push(sessionSection({
      id: hasFolderSections ? 'sessGrpUnfiled' : 'sessGrpActive',
      groupKey: hasFolderSections ? 'folders' : 'active',
      dataFolder: hasFolderSections ? UNFILED_KEY : undefined,
      label: hasFolderSections
        ? PDC.t('gui.session.unfiled', null, 'Unfiled')
        : PDC.t('gui.session.groups_active', null, 'Active'),
      rows: groups.active,
      open: hasFolderSections
        ? S.ui.sessionFolderOpen[UNFILED_KEY] !== false
        : !!S.ui.sessionGroupsOpen.active,
      onToggle: () => toggleSessionSection(
        hasFolderSections ? 'folders' : 'active', hasFolderSections ? UNFILED_KEY : ''),
      renderRow: renderTop,
    }));
  }
  if (groups.needs_attention.length) {
    sections.push(sessionSection({
      id: 'sessGrpAttn', groupKey: 'needs_attention',
      label: PDC.t('gui.session.groups_needs_attention', null, 'Needs Attention'),
      rows: groups.needs_attention, open: !!S.ui.sessionGroupsOpen.needs_attention,
      onToggle: () => toggleSessionSection('needs_attention'), renderRow: renderTop,
    }));
  }
  if (groups.archived.length) {
    // The archived rail starts collapsed (archived: false); any explicit
    // archived filter opens it so unarchive flows stay reachable.
    const archivedOpen = arch !== '0' ? true : !!S.ui.sessionGroupsOpen.archived;
    sections.push(sessionSection({
      id: 'sessGrpArchived', groupKey: 'archived',
      label: PDC.t('gui.session.groups_archived', null, 'Archived'),
      rows: groups.archived, open: archivedOpen,
      title: PDC.t('gui.session.archived_collapsed', null, 'Archived sessions are collapsed by default.'),
      onToggle: () => toggleSessionSection('archived'), renderRow: renderTop,
    }));
  }
  const filterBtn = (val, label) => html`
    <button type="button"
            class=${'ghost small' + (arch === val ? ' primary' : '')}
            aria-pressed=${arch === val ? 'true' : 'false'}
            data-archived-filter=${val}
            onClick=${() => setArchivedFilter(val)}>${label}</button>`;
  const filterCount = activeSessionFilterCount();
  const selCount = S.ui.sessionSelection.size;
  return html`
    <div class="sess-side" id="sessionSide">
      <${WorkspaceSwitcher} />
      <${ProjectInboxPanel} />
      <div class="row" style="gap:6px;flex-wrap:wrap">
        <input type="search" class="sess-search grow" id="sessionSearch" value=${query}
               placeholder=${PDC.t('gui.session.search_hint', null, 'Search title, tag, branch, model and content')}
               aria-label=${PDC.t('gui.session.search', null, 'Search saved sessions')}
               oninput=${(e) => setSessionQuery(e.target.value)} />
        <span data-session-chip="archived" class="row" role="group" style="gap:4px"
              id="sessionArchivedFilter" aria-label=${PDC.t('gui.session.filter_label', null, 'Session filter')}>
          ${filterBtn('0', PDC.t('gui.session.filter_active', null, PDC.lang === 'es' ? 'Activas' : 'Active'))}
          ${filterBtn('only', PDC.t('gui.session.filter_archived', null, PDC.lang === 'es' ? 'Archivadas' : 'Archived'))}
          ${filterBtn('1', PDC.t('gui.session.filter_all', null, PDC.lang === 'es' ? 'Todas' : 'All'))}
        </span>
        <button type="button" class="ghost small" id="cutoverOpen"
                onClick=${() => openCutover()}>${PDC.t('gui.cutover.open', null, 'Cutover')}</button>
      </div>
      <div class="sess-search-meta">
        <span class="muted small-text">${PDC.t('gui.session.search_hint', null, 'Search title, tag, branch, model and content')}</span>
        ${searching && S.ui.sessionSearchMs ? html`
          <span class="sess-search-ms" id="sessionSearchMs">${S.ui.sessionSearchMs} ms</span>` : null}
      </div>
      <div class="sess-chips" id="sessionChips" role="group"
           aria-label=${PDC.t('gui.session.filters', null, 'Filters')}>
        <select class="sess-chip-folder" data-session-chip="folder"
                aria-label=${PDC.t('gui.session.filter_folder', null, 'Folder')}
                onChange=${(e) => setSessionFilter('folder', e.target.value)}>
          <option value="">${PDC.t('gui.session.filter_folder', null, 'Folder')}</option>
          ${(S.ui.sessionFolderRows || []).map((name) => html`
            <option key=${name} value=${name} selected=${S.ui.sessionFilters.folder === name}>${name}</option>`)}
          <option value=${UNFILED_KEY} selected=${S.ui.sessionFilters.folder === UNFILED_KEY}>${
            PDC.t('gui.session.unfiled', null, 'Unfiled')}</option>
        </select>
        <input type="text" class="sess-chip-tag" data-session-chip="tag" value=${S.ui.sessionFilters.tag || ''}
               placeholder=${PDC.t('gui.session.filter_tag', null, 'Tag')}
               aria-label=${PDC.t('gui.session.filter_tag', null, 'Tag')}
               oninput=${(e) => setSessionFilter('tag', e.target.value)} />
        <input type="text" class="sess-chip-branch" data-session-chip="branch" value=${S.ui.sessionFilters.branch || ''}
               placeholder=${PDC.t('gui.session.filter_branch', null, 'Branch')}
               aria-label=${PDC.t('gui.session.filter_branch', null, 'Branch')}
               oninput=${(e) => setSessionFilter('branch', e.target.value)} />
        <input type="text" class="sess-chip-model" data-session-chip="model" value=${S.ui.sessionFilters.model || ''}
               placeholder=${PDC.t('gui.session.filter_model', null, 'Model')}
               aria-label=${PDC.t('gui.session.filter_model', null, 'Model')}
               oninput=${(e) => setSessionFilter('model', e.target.value)} />
        ${filterCount ? html`<span class="sess-filter-summary" id="sessionFilterSummary">${filterCount}</span>` : null}
        <button type="button" class="ghost small" id="sessionFiltersClear"
                onClick=${() => clearSessionFilters()}>${PDC.t('gui.session.clear_filters', null, 'Clear filters')}</button>
      </div>
      ${selCount ? html`
        <div id="sessionBulkBar" class="sess-bulkbar" role="toolbar"
             aria-label=${PDC.t('gui.session.bulk_archive', null, 'Archive sessions')}>
          <span class="sess-bulk-count">${PDC.t('gui.session.selected_count', { count: selCount }, selCount + ' selected')}</span>
          <button type="button" id="sessionBulkArchive" class="small"
                  onClick=${() => sessionBulk('archive')}>${PDC.t('gui.session.bulk_archive', null, 'Archive sessions')}</button>
          <button type="button" id="sessionBulkDelete" class="small danger"
                  onClick=${() => sessionBulk('delete')}>${PDC.t('gui.session.bulk_delete', null, 'Delete sessions')}</button>
          <button type="button" id="sessionBulkClear" class="ghost small"
                  onClick=${() => clearSessionSelection()}>${PDC.t('gui.session.bulk_clear', null, 'Clear')}</button>
        </div>` : null}
      ${S.ui.linkedSessionId ? html`<${LinkedDrawer} />` : null}
      <div class="sess-list" id="sessionList" onKeyDown=${onSessionListKeyDown}>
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
        ${sections}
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

export { ATTN_LABELS, InboxCard, LinkedDrawer, ProjectInboxPanel, SearchMessageList, SessionTabItem, SessionsSidebar, SupervisionSection, WorkspaceSwitcher, applyTabOrder, attentionBadge, clearScopedDraft, clearSessionFilters, clearSessionSelection, closeGuiSession, dedupeWorkspacePaths, ensureOrgState, groupSessionRows, inboxEntry, inboxList, inboxUrlFocus, loadInbox, loadRecentSessions, loadSessionFolders, loadWorkspaceBadges, normalizeInbox, normalizeWorkspacePath, persistSessionDrafts, pruneScopedMap, readPinnedWorkspaces, readScopedDraft, readSessionDrafts, rememberComposerSelection, reorderGuiTabs, restoreComposerEditor, safeJsonMap, scopeKey, sessionBulk, sessionStatusMeta, setSessionFilter, threadScopeKey, toggleSessionsSidebar, workspaceEntries, writePinnedWorkspaces, writeScopedDraft };
