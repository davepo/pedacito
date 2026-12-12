// pedacito gui view -- Sessions sidebar, lifecycle actions & in-thread search (WP-9011).
// Native ES module, no build, fully offline. Extracted from app.js to keep
// app.js lean while giving users Open/Resume, Fork, Export, Delete and
// Ctrl+F in-thread search + per-message actions (Edit / Resend / Fork).

import { html } from '../vendor.js';
import { MessageView, inputEl } from './chat.js';
import { PDC, S, emit, loadSnapshot, newThread, setView, writeDraft } from '../app.js';

function loadRecentSessions() {
  PDC.api('/api/sessions').then((j) => {
    if (!j.ok) return;
    S.ui.sessionRecent = j.sessions || [];
    emit();
  });
}

let sessionSearchTimer = 0;
function runSessionSearch() {
  const text = (S.ui.sessionQuery || '').trim();
  if (!text) { S.ui.sessionHits = null; emit(); return; }
  PDC.api('/api/sessions/search?q=' + encodeURIComponent(text) + '&scope=repo&archived=0').then((j) => {
    if ((S.ui.sessionQuery || '').trim() !== text) return;   // a newer query is in flight
    const seen = new Set();
    S.ui.sessionHits = j.ok ? (j.hits || []).filter((hit) => {
      if (seen.has(hit.session_id)) return false;
      seen.add(hit.session_id);
      return true;
    }) : [];
    emit();
  });
}

function setSessionQuery(q) {
  S.ui.sessionQuery = q;
  clearTimeout(sessionSearchTimer);
  sessionSearchTimer = setTimeout(runSessionSearch, 220);
  emit();
}

function toggleSessionsSidebar() {
  S.ui.sessionsOpen = !S.ui.sessionsOpen;
  if (S.ui.sessionsOpen) loadRecentSessions();
  emit();
}

function sessionAction(kind, row) {
  let body;
  if (kind === 'pin') body = { pinned: !row.pinned };
  else if (kind === 'archive') body = { archived: !row.archived };
  else {
    const title = window.prompt(PDC.t('gui.session.rename_prompt', null, 'Rename session'), row.title || '');
    if (!title || !title.trim()) return;
    body = { title: title.trim() };
  }
  PDC.api('/api/sessions/' + encodeURIComponent(row.session_id) + '/' + kind, body).then((j) => {
    if (!j.ok) { PDC.toast(j.detail || 'Could not update that session.', true); return; }
    loadRecentSessions();
    runSessionSearch();
  });
}

// F-02: full session lifecycle -- Open / Resume, Fork, Export, Delete.
function sessionOpen(row) {
  PDC.api('/api/sessions/' + encodeURIComponent(row.session_id) + '/open', {}).then((j) => {
    if (!j.ok) { PDC.toast(j.detail || 'Could not open that session.', true); return; }
    PDC.toast('Session opened (' + (j.turns || 0) + ' turns).');
    loadSnapshot();
  });
}

function sessionFork(row) {
  const branch = window.prompt(PDC.t('gui.session.fork_prompt', null, 'Fork branch name'), 'fork-' + Date.now());
  if (!branch || !branch.trim()) return;
  PDC.api('/api/sessions/' + encodeURIComponent(row.session_id) + '/fork',
    { branch: branch.trim() }).then((j) => {
    if (!j.ok) { PDC.toast(j.detail || 'Could not fork that session.', true); return; }
    loadRecentSessions();
  });
}

function sessionDelete(row) {
  if (!window.confirm(PDC.t('gui.session.delete_prompt', null, 'Delete this session and its turns? This cannot be undone.'))) return;
  PDC.api('/api/sessions/' + encodeURIComponent(row.session_id) + '/delete', {}).then((j) => {
    if (!j.ok) { PDC.toast(j.detail || 'Could not delete that session.', true); return; }
    loadRecentSessions();
    runSessionSearch();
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

// ---- in-thread search + per-message actions (F-02) ----
function messageSearchText(m) {
  return (String(m.text || '') + ' ' + String(m.head || '') + ' '
    + String(m.role || '') + ' ' + String(m.kind || '')).toLowerCase();
}

function matchesSearch(m) {
  const q = (S.search.q || '').trim().toLowerCase();
  if (!q) return true;
  return messageSearchText(m).indexOf(q) >= 0;
}

function resendMessage(m) {
  if (!m) return;
  const text = String(m.text || '');
  S.drafts[S.mode] = text;
  writeDraft(text);
  if (inputEl) { inputEl.value = text; inputEl.focus(); }
  setView('chat');
  emit();
}

function editMessage(m) { resendMessage(m); }

function forkFromMessage(m) {
  if (!m) return;
  const sid = S.status && S.status.active_thread_store_id;
  if (sid) {
    PDC.api('/api/sessions/' + encodeURIComponent(sid) + '/fork',
      { branch: 'fork-' + Date.now() }).then((j) => {
      if (!j.ok) { PDC.toast(j.detail || 'Could not fork from here.', true); return; }
      loadRecentSessions();
      PDC.toast('Forked from this message.');
    });
  } else {
    newThread();
  }
}

function SearchMessageList() {
  const msgs = S.msgs.filter(matchesSearch);
  return html`
    <div id="messages" class="searching">
      ${!msgs.length ? html`<div class="muted small-text" style="padding:12px">
        ${PDC.t('gui.search.none', null, 'No messages match your search.')}</div>` : null}
      ${msgs.map((m) => html`
        <div key=${m.id} class="search-hit">
          <${MessageView} m=${m} />
          <div class="msg-actions">
            <button class="ghost small" title=${PDC.t('gui.msg.edit', null, 'Edit this message')}
                    onClick=${() => editMessage(m)}>${PDC.t('gui.msg.edit', null, 'Edit')}</button>
            <button class="ghost small" title=${PDC.t('gui.msg.resend', null, 'Resend this message')}
                    onClick=${() => resendMessage(m)}>${PDC.t('gui.msg.resend', null, 'Resend')}</button>
            <button class="ghost small" title=${PDC.t('gui.msg.fork', null, 'Fork from here')}
                    onClick=${() => forkFromMessage(m)}>${PDC.t('gui.msg.fork', null, 'Fork from here')}</button>
          </div>
        </div>`)}
    </div>`;
}

function SessionsSidebar() {
  const query = S.ui.sessionQuery || '';
  const searching = !!query.trim();
  const rows = searching ? (S.ui.sessionHits || []) : (S.ui.sessionRecent || []);
  return html`
    <div class="sess-side" id="sessionSide">
      <input type="search" class="sess-search" id="sessionSearch" value=${query}
             placeholder=${PDC.t('gui.session.search', null, 'Search saved sessions')}
             oninput=${(e) => setSessionQuery(e.target.value)} />
      <div class="sess-list">
        ${!rows.length ? html`<div class="muted small-text">${searching
          ? PDC.t('gui.session.no_hits', null, 'No matching sessions.')
          : PDC.t('gui.session.none', null, 'No saved sessions yet.')}</div>` : null}
        ${rows.map((row) => html`
          <div key=${row.session_id} class=${'sess-row' + (row.archived ? ' archived' : '')}>
            <div class="sess-row-main" role="button" tabindex="0"
                 title=${PDC.t('gui.session.open_title', null, 'Open this session in the chat')}
                 onClick=${() => sessionOpen(row)}
                 onKeyDown=${(e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); sessionOpen(row); } }}>
              <div class="sess-row-title">
                ${row.pinned ? html`<span class="sess-pill">pinned</span>` : null}
                <span class="sess-row-name">${row.title || row.session_id}</span>
                ${row.git_branch ? html`<span class="sess-pill">${row.git_branch}</span>` : null}
              </div>
              ${row.snippet ? html`<div class="sess-snippet">${row.snippet}</div>` : null}
            </div>
            <div class="sess-row-actions">
              <button class="ghost small" onClick=${() => sessionOpen(row)}>${PDC.t('gui.session.open', null, 'Open')}</button>
              <button class="ghost small" onClick=${() => sessionFork(row)}>${PDC.t('gui.session.fork', null, 'Fork')}</button>
              <button class="ghost small" onClick=${() => sessionExport(row, 'md')}>${PDC.t('gui.session.export', null, 'Export')}</button>
              <button class="ghost small" onClick=${() => sessionAction('pin', row)}>${row.pinned ? 'Unpin' : 'Pin'}</button>
              <button class="ghost small" onClick=${() => sessionAction('rename', row)}>Rename</button>
              <button class="ghost small" onClick=${() => sessionAction('archive', row)}>${row.archived ? 'Unarchive' : 'Archive'}</button>
              <button class="ghost small danger" onClick=${() => sessionDelete(row)}>${PDC.t('gui.session.delete', null, 'Delete')}</button>
            </div>
          </div>`)}
      </div>
    </div>`;
}

export { SearchMessageList, SessionsSidebar, loadRecentSessions, toggleSessionsSidebar };
