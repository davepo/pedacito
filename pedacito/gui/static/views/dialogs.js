// pedacito gui view -- Project & helper modals: Browse, Security preflight,
// BTW, Thread rename/delete, Restore, Rename Symbol, Memory, Consolidate,
// Checks, Prune & Reset (extracted from app.js).
import { $, BASE_DOC_TITLE, PDC, RT, S, applyStatus, callSettings, clear, emit, h, job, loadSettingsModule, lsGet, lsSet, refreshState, sanitizeDesktopBody } from '../app.js';
import { helpClose, swapTranscript } from './workspace.js';
import { downloadText } from './diagnostics.js';

function _needRoot() {
  if (!S.status.root) { PDC.toast('Open a project first.', true); return false; }
  return true;
}

function _bytesText(n) {
  n = Number(n || 0);
  return n >= 1048576 ? (n / 1048576).toFixed(1) + ' MB'
    : n >= 1024 ? (n / 1024).toFixed(1) + ' KB' : n + ' B';
}

// Folder browser (used by the header, settings and the New-project option).
function browseDialog(opts) {
  const st = { path: opts.start || '', hidden: false, picked: '' };
  const pathIn = h('input', { type: 'text', class: 'grow mono', spellcheck: false });
  const list = h('div', { class: 'fb-list' });
  const info = h('div', { class: 'muted small-text', style: 'margin-top:6px' });
  let m;
  const go = (path) => {
    PDC.api('/api/fs?path=' + encodeURIComponent(path || '') + '&files=' + (opts.files ? 1 : 0) + '&hidden=' + (st.hidden ? 1 : 0)).then((j) => {
      st.path = j.path; pathIn.value = j.path; st.picked = '';
      clear(list);
      if (j.parent) list.appendChild(item('\u21B0', '..', () => go(j.parent)));
      j.entries.forEach((e) => {
        const full = j.path.replace(/[\\/]$/, '') + (j.path.indexOf('\\') >= 0 && j.path.indexOf('/') < 0 ? '\\' : '/') + e.name;
        if (e.dir) list.appendChild(item('\uD83D\uDCC1', e.name, () => go(full), e.project ? 'project' : ''));
        else list.appendChild(item('\uD83D\uDCC4', e.name, (el) => pick(el, full), ''));
      });
      info.textContent = j.error || (j.truncated ? 'List truncated.' : (j.entries.length + ' entries'));
    });
  };
  const pick = (el, full) => {
    Array.prototype.forEach.call(list.children, (c) => c.classList.remove('sel'));
    el.classList.add('sel'); st.picked = full;
    if (opts.files) { opts.onPick(full); m.close(); }
  };
  const item = (icon, name, fn, tag) => {
    const el = h('div', { class: 'fb-item' }, h('span', { class: 'ico', text: icon }), h('span', { text: name }), tag ? h('span', { class: 'proj', text: tag }) : null);
    el.addEventListener('click', () => fn(el));
    return el;
  };
  pathIn.addEventListener('keydown', (e) => { if (e.key === 'Enter') go(pathIn.value); });
  const body = h('div', {}, h('div', { class: 'row', style: 'margin-bottom:8px' }, pathIn,
    h('button', { text: 'Go', onclick: () => go(pathIn.value) }),
    h('label', { class: 'chk' }, h('input', { type: 'checkbox', onchange: (e) => { st.hidden = e.target.checked; go(st.path); } }), 'hidden')), list, info);
  const buttons = [{ label: 'Cancel' }];
  if (!opts.files) buttons.push({ label: opts.pickLabel || 'Use this folder', primary: true, onclick: () => opts.onPick(st.path) });
  m = PDC.modal(opts.title || 'Choose', body, buttons);
  go(st.path);
}

// ---- /btw side question -----------------------------------------------------
function askBtw(question) {
  question = (question || '').trim();
  if (!question) return;
  S.btw.open = true;
  S.btw.unread = false;
  S.btw.busy = true;
  S.btw.query = question;
  S.btw.answer = null;
  S.btw.error = '';
  emit();
  const landed = () => { if (!S.btw.open) S.btw.unread = true; };
  PDC.api('/api/btw', { question }).then((j) => {
    S.btw.busy = false;
    if (j._status !== 200 || !j.ok) S.btw.error = j.error || j.detail || 'The side question failed.';
    else S.btw.answer = j;
    landed();
    emit();
  }, () => {
    S.btw.busy = false;
    S.btw.error = 'The GUI server did not answer.';
    landed();
    emit();
  });
}
function btwToggle() { S.btw.open = !S.btw.open; if (S.btw.open) S.btw.unread = false; emit(); }
function btwClose() { S.btw.open = false; emit(); }
function btwClear() { S.btw = { open: false, unread: false, busy: false, query: '', answer: null, error: '' }; emit(); }

// ---- thread dialogs ---------------------------------------------------------
function renameThread() {
  const s = S.status;
  if (!s.active_thread_id) { PDC.toast('There is no open conversation to rename.', true); return; }
  const inp = h('input', {
    type: 'text', class: 'grow', value: s.thread_title || '',
    maxlength: '120', spellcheck: false, autocomplete: 'off',
    placeholder: 'a name for this conversation',
  });
  const go = () => {
    const t = (inp.value || '').trim();
    if (!t) { PDC.toast('A conversation needs a name.', true); return; }
    PDC.api('/api/threads/rename', { id: s.active_thread_id, title: t }).then((j) => {
      if (!j.ok) { PDC.toast(j.detail || 'could not rename', true); return; }
      PDC.toast('Conversation renamed to \u201c' + j.title + '\u201d.');
      swapTranscript();
    });
  };
  const m = PDC.modal('Rename conversation', h('div', {},
      inp,
      h('div', {
        class: 'muted small-text', style: 'margin-top:8px',
        text: 'Hand-picked names stick: neither the first message nor Clear chat will overwrite this one.',
      })),
    [{ label: 'Cancel' }, { label: 'Rename', primary: true, onclick: go }],
    { narrow: true });
  inp.addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); m.close(); go(); } });
  setTimeout(() => { inp.focus(); inp.select(); }, 30);
}

function deleteCurrentThread() {
  const s = S.status;
  PDC.confirm('Delete \u201c' + (s.thread_title || 'this conversation') +
              '\u201d?\n\nIts thread file under .pedacito/gui/threads/ is removed. This cannot be undone.',
              'Delete', true).then((ok) => {
    if (!ok) return;
    PDC.api('/api/threads/delete', { id: s.active_thread_id }).then((j) => {
      if (!j.ok) { PDC.toast(j.detail || 'could not delete', true); return; }
      PDC.toast('Conversation deleted.');
      swapTranscript();
    });
  });
}

// ---- Non-blocking secret guard: preflight + 3-way choice --------------------
function askSecurityChoice(scan) {
  return new Promise((resolve) => {
    let settled = false;
    const done = (v) => { if (!settled) { settled = true; resolve(v); } };
    const rows = (scan.findings || []).map((f) => h('li', {
      key: f.fingerprint, class: 'security-row',
    },
      h('code', { text: f.file + ':' + f.line }),
      h('span', { class: 'mask', text: '[' + f.kind + '] ' + f.masked_preview })));
    const body = h('div', {},
      h('p', {
        class: 'muted', style: 'margin-top:0',
        text: 'These credentials are about to be sent to ' + (scan.provider || 'an external provider') + ':',
      }),
      h('ul', { class: 'security-list' }, rows),
      h('p', { class: 'muted', text: 'Acknowledge & Send As-Is keeps the request unchanged and will not ask again for these keys. Redact Secrets & Send replaces each with <REDACTED_SECRET>.' }));
    PDC.modal('Secrets detected in this request', body, [
      { label: 'Cancel', onclick: () => done(null) },
      { label: 'Redact Secrets & Send', primary: true, onclick: () => done('redact') },
      { label: 'Acknowledge & Send As-Is', onclick: () => done('ack') },
    ], { wide: true, onClose: () => done(null) });
  });
}

async function securityPreflight(body) {
  let scan = null;
  try {
    const st = S.status || {};
    scan = await PDC.api('/api/security/scan', {
      text: body.text || '',
      mode: body.mode || '',
      profile: body.profile || '',
      hybrid: !!body.hybrid,
      architect_provider: body.architect_provider || '',
      architect_model: body.architect_model || '',
      auto_route_specialties: !!st.auto_route_specialties,
      attachments: (body.attachments || [])
        .filter((a) => a && a.kind !== 'image')
        .map((a) => ({ name: a.name, text: a.text })),
    });
  } catch (e) { return { send: true, choice: '' }; }
  if (!scan || !scan.needs_confirmation) return { send: true, choice: '' };
  const choice = await askSecurityChoice(scan);
  if (!choice) return { send: false, choice: '' };
  if (choice === 'ack') {
    const fps = (scan.findings || []).map((f) => f.fingerprint);
    if (fps.length) PDC.api('/api/security/ack', { fingerprints: fps }).catch(() => {});
  }
  return { send: true, choice };
}

function restoreDialog() {
  const snaps = S.status.snapshots || [];
  const sel = h('select', {}, snaps.map((n, i) => h('option', { value: n, text: n + (i === 0 ? '  (newest)' : '') })));
  PDC.modal(PDC.t('gui.menu.restore_backup', null, 'Restore a backup'), h('div', {}, h('p', { text: PDC.t('gui.restore_backup.body', null, 'Copies the chosen snapshot back over the working tree. Files changed since then are overwritten; files created since stay on disk.') }), sel), [
    { label: PDC.t('common.cancel', null, 'Cancel') },
    {
      label: PDC.t('common.restore', null, 'Restore'), danger: true,
      onclick: () => {
        PDC.api('/api/restore', { snapshot: sel.value }).then((j) => { PDC.toast(j.detail || (j.ok ? 'restored' : 'failed'), !j.ok); refreshState(); });
      },
    }], { narrow: true });
}

function openRenameSymbolDialog() {
  if (!S.status.root) { PDC.toast('Open a project first.', true); return; }
  const oldInp = h('input', {
    type: 'text', class: 'grow', spellcheck: false,
    autocomplete: 'off', placeholder: 'current name, e.g. compute_total',
  });
  const newInp = h('input', {
    type: 'text', class: 'grow', spellcheck: false,
    autocomplete: 'off', placeholder: 'new name',
  });
  const scopeInp = h('input', {
    type: 'text', class: 'grow', spellcheck: false,
    autocomplete: 'off', placeholder: 'optional: src/orders.py (only it plus its importers)',
  });
  const out = h('pre', { class: 'diffwrap', style: 'max-height:46vh;overflow:auto;margin:8px 0 0' });
  const row = (label, input) => h('div', { style: 'display:flex;gap:8px;align-items:center;margin-bottom:6px' },
    h('label', { class: 'muted small-text', style: 'min-width:88px', text: label }), input);
  const body = h('div', {},
    row('Rename', oldInp), row('To', newInp), row('Scope file', scopeInp),
    h('div', { class: 'muted small-text', text: 'Exact identifier nodes only (definitions, imports, call sites). Strings and comments are never touched. Python, JavaScript/TypeScript, Go and Rust.' }),
    out);
  const payload = (apply) => {
    const old = (oldInp.value || '').trim(), nw = (newInp.value || '').trim();
    if (!old || !nw) { PDC.toast('Both names are required.', true); return null; }
    if (old === nw) { PDC.toast('The new name equals the old one.', true); return null; }
    const p = { old, new: nw, apply };
    const scope = (scopeInp.value || '').trim();
    if (scope) p.file = scope;
    return p;
  };
  const show = (j) => {
    if (!j.ok) { out.textContent = j.detail || j.error || 'rename failed'; return; }
    if (!(j.files_modified || []).length) {
      out.textContent = 'No exact identifier occurrence found' +
        (j.skipped && j.skipped.length ? '\nskipped: ' + j.skipped.slice(0, 8).join('\n') : '');
      return;
    }
    const head = (j.dry_run ? 'would rename ' : 'renamed ') + j.total_replacements +
      ' occurrence(s) in ' + j.files_modified.length + ' file(s)\n';
    const diffs = j.files_modified.map((rel) => rel + ' (' + (j.per_file[rel] || 0) + ')\n' +
      (j.diffs[rel] || '')).join('\n');
    out.textContent = head + '\n' + diffs;
  };
  const m = PDC.modal('Rename a symbol across the project', body, [
    { label: 'Cancel' },
    {
      label: 'Preview', stay: true,
      onclick: () => {
        const p = payload(false);
        if (p) PDC.api('/api/refactor/rename', p).then(show).catch(() => PDC.toast('server unreachable', true));
      },
    },
    {
      label: 'Rename', danger: true,
      onclick: () => {
        const p = payload(true);
        if (!p) return false;
        PDC.api('/api/refactor/rename', p).then((j) => {
          show(j);
          if (j.ok && (j.files_modified || []).length) {
            PDC.toast(j.total_replacements + ' occurrence(s) renamed in ' + j.files_modified.length +
              ' file(s)' + (j.backup ? '; backup: ' + j.backup : '') + '.');
            refreshState();
          } else if (!j.ok) PDC.toast(j.detail || j.error || 'rename refused', true);
        }).catch(() => PDC.toast('server unreachable', true));
        return false;
      },
    }], { wide: true });
  setTimeout(() => { oldInp.focus(); }, 30);
  return m;
}

function openMemoryDialog() {
  const tr = key => PDC.t('gui.tools.' + key);
  const body = h('div', {});
  const list = h('div', {});
  const note = h('div', { class: 'muted small-text', role: 'status' });
  const text = h('input', {
    type: 'text', class: 'grow', spellcheck: false,
    'aria-label': tr('fact'), placeholder: tr('fact'),
  });
  const scope = h('select', { 'aria-label': tr('scope') }, [
    h('option', { value: 'project', text: tr('project') }),
    h('option', { value: 'global', text: tr('global') }),
  ]);
  const add = h('button', {
    class: 'primary', text: PDC.t('common.save'),
    onclick: () => {
      const t = (text.value || '').trim();
      if (!t) { text.focus(); return; }
      PDC.api('/api/memory', { action: 'add', text: t, scope: scope.value }).then((j) => {
        if (!j.ok) { note.textContent = j.detail; return; }
        text.value = '';
        paint(j);
      });
    },
  });
  function facts(rows) {
    const box = h('div', {});
    if (!rows.length) { box.appendChild(h('div', { class: 'tip', text: tr('empty') })); return box; }
    rows.forEach((e) => {
      const editor = h('input', { class: 'grow', value: e.text, 'aria-label': tr('fact') });
      const update = async (action) => {
        if (action !== 'edit' && !await PDC.confirm(tr('forget') + ': ' + e.text + '?', tr('forget'), true)) return;
        try {
          const j = await PDC.api('/api/memory', { action, scope: e.scope, id: e.id,
            original: e.text, text: action === 'edit' ? editor.value : e.text });
          if (!j.ok) { note.textContent = j.detail; return; }
          paint(j);
          text.focus();
        } catch { note.textContent = PDC.t('errors.connection_failed'); }
      };
      box.appendChild(h('div', { class: 'note-box' },
        h('div', { text: [tr(e.scope), e.kind || e.category, e.hidden_reason || e.status,
          e.annotation, ...(e.sources || [])].filter(Boolean).join(' · ') }),
        h('div', { class: 'row', style: 'flex-wrap:wrap' },
          e.id ? editor : e.text,
          e.id ? h('button', { text: PDC.t('common.save'), onclick: () => update('edit') }) : null,
          h('button', { class: 'danger', text: tr('forget'),
            onclick: () => update(e.id ? 'forget_record' : 'forget') })),
        e.id ? h('details', {}, h('summary', { text: tr('inspect') }),
          h('pre', { style: 'white-space:pre-wrap;overflow-wrap:anywhere', text: JSON.stringify(e, null, 2) })) : null));
    });
    return box;
  }
  function lessons(rows, label) {
    const box = h('div', {});
    if (!rows.length) return box;
    box.appendChild(h('div', { class: 'muted small-text', style: 'margin-top:8px', text: label }));
    rows.forEach((l) => {
      const id = l.lesson_id || '';
      box.appendChild(h('div', { class: 'row small-text', style: 'padding:2px 0' },
        h('span', { class: 'tag', text: l.kind || 'lesson' }),
        h('span', { class: 'grow', text: l.text || '' }),
        id ? h('button', {
          class: 'ghost small danger', text: 'Delete',
          onclick: () => {
            PDC.api('/api/memory', { action: 'forget_lesson', id })
              .then((j) => { PDC.toast('Lesson deleted.'); paint(j); });
          },
        }) : null));
    });
    return box;
  }
  function paint(j) {
    PDC.clear(list);
    if (!j || !j.ok) { note.textContent = (j && j.detail) || 'Could not load project memory.'; return; }
    const records = j.records || [];
    const legacy = (j.entries || []).filter(e => !records.some(r => r.scope === e.scope && r.text === e.text));
    list.appendChild(facts(records.concat(legacy)));
    list.appendChild(h('b', { text: 'Auto-learned repair lessons', style: 'display:block;margin-top:12px' }));
    list.appendChild(h('div', {
      class: 'muted small-text',
      text: 'Distilled from broken -> fixed runs. Hints, not truth; delete one that no longer applies.',
    }));
    list.appendChild(lessons(j.lessons || [], 'Live lessons'));
    list.appendChild(lessons(j.promoted || [], 'Promoted into path-scoped rules'));
    list.appendChild(lessons(j.retired || [], 'Retired (zero measured effect)'));
    note.textContent = j.project_file || '';
  }
  const global = h('input', { type: 'checkbox' });
  body.appendChild(h('div', { class: 'row', style: 'flex-wrap:wrap;margin-bottom:10px' }, text, scope, add));
  body.appendChild(h('div', { class: 'row', style: 'flex-wrap:wrap' },
    h('label', {}, global, ' ' + tr('global')),
    h('button', { text: tr('redacted'), onclick: async () => {
      try {
        const result = await PDC.api('/api/memory', { action: 'export', include_global: global.checked });
        if (result.ok) downloadText('memory.md', result.markdown);
        else note.textContent = result.detail;
      } catch { note.textContent = PDC.t('errors.connection_failed'); }
    } })));
  body.appendChild(note);
  body.appendChild(list);
  PDC.modal(PDC.t('gui.menu.memory'), body, [{ label: PDC.t('common.close') }], { wide: true });
  PDC.api('/api/memory').then(paint, () => {
    note.textContent = 'The GUI server did not answer.';
  });
}

function consolidateSession() {
  if (job()) { PDC.toast('Stop the running job first.', true); return; }
  PDC.confirm('Consolidate this session?\n\nThe transcript is distilled into a short handoff checkpoint (.pedacito/consolidated_session.md) and the chat restarts from that handoff alone, so the next turn uses far fewer context tokens.',
    'Consolidate').then((ok) => {
    if (!ok) return;
    PDC.api('/api/session/consolidate', {}).then((j) => {
      if (!j.ok) { PDC.toast(j.detail || 'could not consolidate', true); return; }
      PDC.toast('Consolidated: ~' + PDC.fmtInt(j.before_tokens) + ' \u2192 ~' + PDC.fmtInt(j.after_tokens) + ' tokens.');
      if (j.status) applyStatus(j.status);
    }, () => PDC.toast('The GUI server did not answer.', true));
  });
}

function checksDialog() {
  if (!_needRoot()) return;
  const out = h('pre', { class: 'diffwrap', style: 'max-height:52vh;overflow:auto;margin:8px 0 0' });
  const status = h('div', { class: 'muted small-text' });
  const buttons = h('div', { class: 'row', style: 'margin-bottom:8px' });
  const kinds = [
    ['diagnose', 'Linter / Typecheck (diagnose)', 'Runs the project\u2019s own ruff/pyflakes/mypy/tsc/cargo/... checks.'],
    ['webcheck', 'Static Web Contracts (webcheck)', 'Missing <script src> targets, DOM ids, ESM behind classic scripts, undeclared imports.'],
    ['domcheck', 'Headless DOM Smoke Check (domcheck)', 'Loads the entry page in headless Chromium and proves the module graph mounts (needs Playwright).'],
    ['sensors', 'Deterministic Sensors', 'Promoted rule-to-sensor checks (pytest/ruff/typecheck), fail-closed and offline.'],
  ];
  function run(kind, label) {
    status.textContent = 'Running ' + label + '\u2026';
    out.textContent = '';
    PDC.api('/api/project/check', { kind }).then((j) => {
      if (!j.ok) { status.textContent = j.detail || 'the check could not run'; return; }
      status.textContent = (j.passed ? '\u2713 PASS' : '\u2717 findings') + ' \u2014 ' + kind
        + (j.count !== undefined ? ' (' + j.count + ' finding(s))' : '');
      out.textContent = j.report || '(no output)';
      PDC.refreshState();
    }, () => { status.textContent = 'The GUI server did not answer.'; });
  }
  kinds.forEach((k) => {
    buttons.appendChild(h('button', { class: 'small', text: k[1], title: k[2], onclick: () => run(k[0], k[1]) }));
  });
  PDC.modal('Run project checks', h('div', {}, buttons, status, out), [{ label: 'Close' }], { wide: true });
}

function openPruneDialog() {
  const sessions = h('input', { type: 'number', min: 0, placeholder: 'keep newest N' });
  const backups = h('input', { type: 'number', min: 0, placeholder: 'keep newest N' });
  const out = h('div', { class: 'note-box', style: 'margin-top:10px' });
  return PDC.modal('Prune old sessions/backups', h('div', {},
    h('p', { class: 'small-text', text: 'Blank means the config\u2019s keep_sessions / keep_backups value (0 leaves that kind alone). Backups are the undo path: only the oldest beyond the limit go.' }),
    h('div', { class: 'row' },
      h('label', { text: 'Keep sessions' }), sessions,
      h('label', { text: 'Keep backups' }), backups),
    out), [
    { label: 'Cancel' },
    {
      label: 'Preview',
      onclick: () => {
        PDC.api('/api/project/prune', {
          keep_sessions: sessions.value || undefined,
          keep_backups: backups.value || undefined, dry_run: true,
        }).then((j) => { out.className = 'note-box'; out.textContent = j.ok ? j.summary : (j.detail || 'failed'); });
        return false;
      },
    },
    {
      label: 'Prune', danger: true,
      onclick: () => {
        PDC.api('/api/project/prune', {
          keep_sessions: sessions.value || undefined,
          keep_backups: backups.value || undefined,
        }).then((j) => {
          out.className = 'note-box';
          out.textContent = j.ok ? j.summary : (j.detail || 'failed');
          if (j.ok) { PDC.toast(j.summary); refreshState(); }
        });
        return false;
      },
    }], { wide: true });
}

function openResetDialog() {
  const keepMemory = h('input', { type: 'checkbox', checked: true });
  const keepConfig = h('input', { type: 'checkbox', checked: true });
  const reindex = h('input', { type: 'checkbox', checked: false });
  const out = h('div', { class: 'note-box', style: 'margin-top:10px' });
  const confirm = h('input', { type: 'checkbox' });
  const body = h('div', {},
    h('p', { class: 'small-text', text: PDC.t('gui.reset.body', null, 'Deletes this project\u2019s .pedacito/ runtime state (index, sessions, consolidated handoff, backups, events, memory unless kept, generated rules without the authored checkbox) and the auto-plan file (PLAN.md). Source code and .pedacito.toml are never touched. Running background servers are stopped first.') }),
    h('div', { class: 'reset-checks' },
      h('label', { class: 'chk' }, keepMemory, ' ' + PDC.t('gui.reset.keep_memory', null, 'Keep remembered facts (memory.md)')),
      h('label', { class: 'chk' }, keepConfig, ' ' + PDC.t('gui.reset.keep_config', null, 'Keep authored rules, skills & prompts')),
      h('label', { class: 'chk' }, reindex, ' ' + PDC.t('gui.reset.reindex', null, 'Rebuild the static index after reset')),
      h('label', { class: 'chk' }, confirm, ' ' + PDC.t('gui.reset.confirm', null, 'I understand the index and backups will be removed'))),
    out);
  const options = () => ({
    keep_memory: keepMemory.checked,
    keep_config: keepConfig.checked,
    reindex: reindex.checked,
  });
  const show = (j, dry) => {
    if (!j.ok) { out.className = 'note-box err'; out.textContent = j.detail || 'reset failed'; return; }
    out.className = 'note-box';
    PDC.clear(out);
    out.appendChild(h('b', { text: dry ? PDC.t('gui.reset.preview_nothing', null, 'Preview (nothing deleted)') : PDC.t('gui.reset.complete', null, 'Reset complete') }));
    out.appendChild(h('div', {
      class: 'small-text',
      text: dry
        ? PDC.t('gui.reset.preview_files', { files: j.files || 0, bytes: _bytesText(j.bytes) },
            (j.files || 0) + ' file(s), ' + _bytesText(j.bytes) + ' under .pedacito/ would be cleared.')
        : PDC.t('gui.reset.done_files', { files: j.files || 0, bytes: _bytesText(j.bytes) },
            (j.files || 0) + ' file(s), ' + _bytesText(j.bytes) + ' under .pedacito/ were cleared.'),
    }));
    if ((j.running || []).length) {
      out.appendChild(h('div', {
        class: 'small-text',
        text: (dry ? 'Would stop' : 'Stopped') + ' background server(s): ' + (dry ? j.running : j.stopped).join(', '),
      }));
    }
    out.appendChild(h('div', { class: 'small-text', text: 'Kept: ' + ((j.kept || []).join(', ') || '(nothing)') }));
    out.appendChild(h('div', { class: 'small-text', text: 'Removed: ' + ((j.removed || []).join(', ') || '(nothing)') }));
    if (j.plan_file && j.plan_removed) {
      out.appendChild(h('div', { class: 'small-text', text: (dry ? 'Would remove' : 'Removed') + ' plan file: ' + j.plan_file }));
    }
    if (j.reindex_started) out.appendChild(h('div', { class: 'small-text', text: 'Index rebuild started.' }));
  };
  PDC.modal(PDC.t('gui.menu.reset', null, 'Reset project state'), body, [
    { label: PDC.t('common.cancel', null, 'Cancel') },
    {
      label: PDC.t('gui.reset.preview_dry_run', null, 'Preview (Dry Run)'),
      onclick: () => {
        PDC.api('/api/project/reset', { ...options(), dry_run: true }).then((j) => show(j, true));
        return false;
      },
    },
    {
      label: PDC.t('gui.reset.confirm_ok', null, 'Reset it'), danger: true,
      onclick: () => {
        if (!confirm.checked) { PDC.toast(PDC.t('gui.reset.tick_confirm', null, 'Tick the confirmation first.'), true); return false; }
        PDC.api('/api/project/reset', options()).then((j) => {
          show(j, false);
          if (j.ok) { PDC.toast(j.summary || PDC.t('gui.reset.done', null, 'Project state reset.')); refreshState(); }
        });
        return false;
      },
    }], { wide: true });
}


// ---- shared dialog / helper functions (extracted from app.js) ----------------
function promptDialog(title, initial, okLabel, placeholder, opts) {
  return new Promise((resolve) => {
  if (typeof okLabel === 'object' && okLabel !== null) {
    opts = okLabel; okLabel = opts.okLabel; placeholder = opts.placeholder;
  } else if (typeof placeholder === 'object' && placeholder !== null) {
    opts = placeholder; placeholder = opts.placeholder;
  }
  opts = opts || {};
  let done = false;
  const semLabel = okLabel || 'OK';
  const isMulti = !!opts.multiline;
  const preserveWs = !!(opts.preserveWhitespace || isMulti);
  const valOf = () => (preserveWs ? inp.value : inp.value.trim());
  const inp = isMulti
    ? h('textarea', {
        value: initial || '',
        rows: String(opts.rows || 8),
        spellcheck: false,
        class: 'grow mono queue-edit-ta',
        style: 'width:100%;min-height:140px;white-space:pre;overflow:auto;',
        placeholder: placeholder || '',
      })
    : h('input', {
        type: opts.password ? 'password' : 'text',
        value: initial || '',
        autocomplete: opts.password ? 'off' : null,
        class: 'grow',
        placeholder: placeholder || '',
      });
  const body = isMulti
    ? h('div', {},
        opts.note ? h('p', { class: 'muted small-text', style: 'margin:0 0 8px', text: opts.note }) : null,
        inp)
    : h('div', { class: 'row' }, inp);
  const submit = (closeFn) => {
    const out = valOf();
    if (opts.validate) {
      const err = opts.validate(out);
      if (err) { PDC.toast(err, true); return false; }
    }
    done = true;
    if (closeFn) closeFn();
    resolve(out);
    return true;
  };
  const noPersona = !!opts.noPersona;
  const cancelText = noPersona ? PDC.t('common.cancel', null, 'Cancel') : PDC.personaLabel('cancel', 'Cancel');
  const okText = noPersona ? semLabel : PDC.picardText(semLabel);
  const m = PDC.modal(title || 'Prompt', body, [
    { label: cancelText, title: noPersona ? null : (PDC.picardTitle('Cancel') || null), noPersona: noPersona, onclick: () => { done = true; resolve(null); } },
    { label: okText, title: noPersona ? null : PDC.picardTitle(semLabel), primary: true, noPersona: noPersona, stay: true, onclick: (close) => submit(close) }
  ], { narrow: !isMulti, wide: isMulti, onClose: () => { if (!done) resolve(null); } });
  inp.addEventListener('keydown', (e) => {
    if (isMulti) {
      if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) { e.preventDefault(); submit(m.close); }
      return;
    }
    if (e.key === 'Enter') { e.preventDefault(); submit(m.close); }
  });
  setTimeout(() => { inp.focus(); }, 30);
  });
}

function showExitError(detail) {
  const body = h('div', {},
    h('div', {
      id: 'exitError', class: 'note-box err', role: 'alert',
      text: PDC.t('gui.exit_failed', { detail: detail }, 'Could not stop the GUI server: ' + detail),
    }),
    h('p', {
      class: 'muted small-text', style: 'margin:8px 0 0',
      text: PDC.t('gui.exit_failed_hint', null,
        'Try again. If it still fails, close the terminal window running pedacito gui.'),
    }));
  PDC.modal(PDC.t('gui.exit_failed_title', null, 'Could not stop the server'), body, [
    { label: PDC.t('common.close', null, 'Close'), noPersona: true },
    { label: PDC.t('common.retry', null, 'Retry'), primary: true, noPersona: true,
      onclick: () => { stopGuiServer(); } },
  ], { narrow: true });
}

function stopGuiServer() {
  return PDC.api('/api/shutdown', {}).then((j) => {
    const statusOk = !j || j._status === undefined || (j._status >= 200 && j._status < 300);
    if (!j || j.ok === false || !statusOk) {
      const detail = (j && (j.detail || j.error)) || PDC.t('errors.unknown', null, 'Something went wrong.');
      const err = new Error(detail);
      err.detail = detail;
      throw err;
    }
    document.body.replaceChildren(h('div', {
      style: 'padding:80px 20px;text-align:center;font:16px sans-serif;color:#8b91a0',
      text: PDC.t('gui.exit_stopped', null, 'pedacito gui has stopped. You can close this tab.'),
    }));
  }).catch((err) => {
    const detail = (err && err.detail)
      ? err.detail
      : PDC.t('errors.connection_failed', null, 'Could not reach the server.');
    showExitError(detail);
  });
}


function showManualCopyModal(text, prevFocus) {
  const es = PDC.lang === 'es';
  const ta = h('textarea', {
    readonly: true,
    rows: '6',
    spellcheck: false,
    class: 'mono grow',
    style: 'width:100%;min-height:110px;',
    value: text,
  });
  const note = h('p', {
    class: 'muted small-text',
    style: 'margin:0 0 8px',
    text: es
      ? 'El portapapeles del navegador fue denegado. Selecciona y copia el texto manualmente (Ctrl/Cmd+C).'
      : 'Clipboard access was denied. Select and copy the text manually (Ctrl/Cmd+C).',
  });
  PDC.modal(
    es ? 'Copiar texto manualmente' : 'Copy text manually',
    h('div', {}, note, ta),
    [{ label: PDC.t('common.close', null, 'Close'), primary: true }],
    {
      wide: true,
      onClose: () => {
        try { if (prevFocus && typeof prevFocus.focus === 'function') prevFocus.focus(); } catch (e) {}
      },
    }
  );
  setTimeout(() => { try { ta.focus(); ta.select(); } catch (e) {} }, 25);
}

function fallbackCopy(text, prevFocus) {
  const ta = h('textarea', {
    value: text,
    readonly: true,
    style: 'position:fixed;left:-9999px;top:0;opacity:0',
  });
  document.body.appendChild(ta);
  let ok = false;
  try {
    ta.focus();
    ta.select();
    if (typeof ta.setSelectionRange === 'function') ta.setSelectionRange(0, String(text || '').length);
    ok = document.execCommand('copy') === true;
  } catch (e) {
    ok = false;
  }
  ta.remove();
  try { if (prevFocus && typeof prevFocus.focus === 'function') prevFocus.focus(); } catch (e) {}
  if (ok) {
    PDC.toast(PDC.t('gui.copy.done', null, 'Copied to the clipboard.'));
    return true;
  }
  const es = PDC.lang === 'es';
  PDC.toast(es
    ? 'No se pudo copiar al portapapeles; selecciona el texto manualmente.'
    : 'Copy failed; select the text manually.', true);
  showManualCopyModal(text, prevFocus);
  return false;
}

function copyText(text) {
  const val = String(text == null ? '' : text);
  const prevFocus = document.activeElement;
  if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
    return navigator.clipboard.writeText(val).then(
      () => {
        PDC.toast(PDC.t('gui.copy.done', null, 'Copied to the clipboard.'));
        return true;
      },
      () => fallbackCopy(val, prevFocus)
    );
  }
  return Promise.resolve(fallbackCopy(val, prevFocus));
}

function openSetting(name) {
  if (name === 'default_profile') { callSettings({ tab: 'profiles' }); return; }
  callSettings({ tab: 'all', search: name });
}

function openPreviewTab() {
  if (S.ws.page) window.open('/preview/' + String(S.ws.page).split('/').map(encodeURIComponent).join('/') + '?v=' + S.ws.previewRev, '_blank', 'noopener,noreferrer');
}

function fireWebNotification(title, body) {
  if (!S.ui.webAlerts || typeof Notification === 'undefined') return;
  if (Notification.permission !== 'granted') return;
  try {
    const safeTitle = sanitizeDesktopBody(title) || 'pedacito';
    const safeBody = sanitizeDesktopBody(body);
    const n = new Notification(safeTitle, { body: safeBody });
    n.onclick = () => { try { window.focus(); } catch (e) {} };
  } catch (e) {}
}

function toggleWebAlerts() {
  if (S.ui.webAlerts) {
    S.ui.webAlerts = false;
    lsSet('pedacito_web_alerts', '0');
    emit();
    return;
  }
  if (typeof Notification === 'undefined') {
    PDC.toast(PDC.t('gui.alerts.unsupported', null, 'Tab-badge alerts enabled (browser Web Notifications unavailable).'));
    S.ui.webAlerts = true;
    lsSet('pedacito_web_alerts', '1');
    emit();
    return;
  }
  if (Notification.permission === 'granted') {
    S.ui.webAlerts = true;
    lsSet('pedacito_web_alerts', '1');
    PDC.toast(PDC.t('gui.alerts.enabled', null, 'Attention notifications enabled.'));
    emit();
    return;
  }
  Notification.requestPermission().then((perm) => {
    S.ui.webAlerts = perm === 'granted';
    lsSet('pedacito_web_alerts', S.ui.webAlerts ? '1' : '0');
    PDC.toast(S.ui.webAlerts
      ? PDC.t('gui.alerts.enabled', null, 'Attention notifications enabled.')
      : PDC.t('gui.alerts.denied', null, 'Browser notification permission was denied.'), !S.ui.webAlerts);
    emit();
  }, () => {});
}


function calibrateProfile(name) {
  if (!name) { PDC.toast('No active profile to calibrate.', true); return; }
  const cal = (S.status.calibration || {})[name] || {};
  if (cal.is_hosted) {
    const model = (S.status.profile_models || {})[name] || S.status.model || '';
    PDC.toast('Calibration is only for local models. Profile \'' + name + '\' (' + model + ') is a hosted provider model and uses provider-table defaults automatically.', true);
    return;
  }
  const promptMsg = cal.is_image_model
    ? PDC.t('gui.cal.probe_image_confirm', { name: name },
        'Probe image profile \u201c' + name + '\u201d?\n\nRuns one fast 512\u00d7512 image check to verify the server and measure latency.')
    : 'Calibrate \u201c' + name + '\u201d?\n\nA short probe: a few timed calls to measure how fast this model answers, how long a prompt it can actually hold, and how reliably it uses tools. The result is stored in its model card and the tuned limits are written to the profile.';
  const okLabel = cal.is_image_model
    ? PDC.t('gui.cal.probe_image', null, 'Probe image')
    : 'Run it';
  const confirmOpts = cal.is_image_model ? { noPersona: true } : undefined;
  PDC.confirm(promptMsg, okLabel, confirmOpts).then((ok) => {
    if (!ok) return;
    PDC.api('/api/models/calibrate', { profile: name, mode: 'quick' }).then((j) => {
      if (!j.ok) { PDC.toast(j.detail || 'could not start the calibration', true); return; }
      PDC.toast((cal.is_image_model ? 'Probing image profile "' : 'Calibrating "') + name + '" \u2014 watch the Output tab.');
      refreshState();
    });
  });
}

function calibrateAllProfiles() {
  if (PDC.calibrateAll) { PDC.calibrateAll(); return; }
  loadSettingsModule().then(() => { if (PDC.calibrateAll) PDC.calibrateAll(); },
    () => PDC.toast(PDC.t('gui.settings_load_failed',
      { detail: 'the settings module failed to load' },
      'Could not open Settings: the settings module failed to load.'), true));
}

const UPDATE_STAGE_RANK = { dev: 0, a: 1, alpha: 1, b: 2, beta: 2,
                            c: 3, rc: 3, pre: 3, preview: 3,
                            post: 5, rev: 5, r: 5 };
function updateVersionKey(text) {
  const m = /^\s*v?(\d+(?:\.\d+)*)(?:[-_.]?(a|alpha|b|beta|c|rc|pre|preview|dev|post|rev|r)[-_.]?(\d*))?/i
    .exec(String(text || ''));
  if (!m) return null;
  const rank = UPDATE_STAGE_RANK[(m[2] || '').toLowerCase()];
  return [m[1].split('.').map(Number),
          rank === undefined ? 4 : rank,
          Number(m[3] || 0)];
}
function isNewerVersion(candidate, base) {
  const a = updateVersionKey(candidate), b = updateVersionKey(base);
  if (!a) return false;
  if (!b) return true;
  const n = Math.max(a[0].length, b[0].length);
  for (let i = 0; i < n; i++) {
    const x = a[0][i] || 0, y = b[0][i] || 0;
    if (x !== y) return x > y;
  }
  return a[1] > b[1] || (a[1] === b[1] && a[2] > b[2]);
}

function setTitleAttention(badge) {
  try {
    document.title = badge ? (badge + ' ' + BASE_DOC_TITLE) : BASE_DOC_TITLE;
  } catch (e) {}
}

function terminalStatusAlert(termStatus) {
  const es = PDC.lang === 'es';
  if (termStatus === 'failed') {
    return {
      title: PDC.t('gui.alerts.job_failed', null, 'Pedacito: Run failed'),
      badge: '\u26A0',
      nonSuccess: true,
    };
  }
  if (termStatus === 'cancelled') {
    return {
      title: PDC.t('gui.alerts.job_cancelled', null, es ? 'Pedacito: Ejecuci\u00f3n detenida' : 'Pedacito: Run stopped'),
      badge: '\u26A0',
      nonSuccess: true,
    };
  }
  if (termStatus === 'partial') {
    return {
      title: PDC.t('gui.alerts.job_partial', null, es ? 'Pedacito: Ejecuci\u00f3n parcial' : 'Pedacito: Run partial'),
      badge: '\u26A0',
      nonSuccess: true,
    };
  }
  if (termStatus === 'blocked') {
    return {
      title: PDC.t('gui.alerts.job_blocked', null, es ? 'Pedacito: Ejecuci\u00f3n bloqueada' : 'Pedacito: Run blocked'),
      badge: '\u26A0',
      nonSuccess: true,
    };
  }
  return {
    title: PDC.t('gui.alerts.job_done', null, 'Pedacito: Run finished'),
    badge: '\u25CF',
    nonSuccess: false,
  };
}

function diffMode() {
  if (!S.review) return 'none';
  return S.ui.diffOpen ? 'expanded' : 'collapsed';
}

function collectImageProfiles(st) {
  const src = st || {};
  const calMap = src.calibration || {};
  const catMap = (src.profile_catalog && typeof src.profile_catalog === 'object' && !Array.isArray(src.profile_catalog))
    ? src.profile_catalog : {};
  const details = Array.isArray(src.profile_details) ? src.profile_details : [];
  const models = Object.assign({}, src.profile_models || {});
  const names = [];
  const add = (n) => { if (n && names.indexOf(n) < 0) names.push(n); };
  Object.keys(calMap).forEach((n) => {
    if (calMap[n] && calMap[n].is_image_model) add(n);
  });
  Object.keys(catMap).forEach((n) => {
    if (catMap[n] && catMap[n].is_image_model) add(n);
    if (catMap[n] && catMap[n].model && !models[n]) models[n] = catMap[n].model;
  });
  details.forEach((d) => {
    if (d && d.is_image_model) add(d.name);
    if (d && d.name && d.model && !models[d.name]) models[d.name] = d.model;
  });
  const activeProf = src.profile || src.default_profile || '';
  return { names, models, activeProf };
};

function paintImageGenProfiles(profSel, setupNote, noProfileLabel, st) {
  const info = collectImageProfiles(st);
  const prev = profSel.value || '';
  clear(profSel);
  if (!info.names.length) {
    profSel.appendChild(h('option', { value: '', text: noProfileLabel }));
    profSel.disabled = true;
    setupNote.hidden = false;
    return;
  }
  profSel.disabled = false;
  info.names.forEach((n) => {
    const m = info.models[n] ? ' \u00B7 ' + info.models[n] : '';
    profSel.appendChild(h('option', { value: n, text: n + m }));
  });
  const wanted = info.names.indexOf(prev) >= 0 ? prev
    : (info.names.indexOf(info.activeProf) >= 0 ? info.activeProf : info.names[0]);
  profSel.value = wanted;
  setupNote.hidden = true;
};

// ---- skills library browser (extracted from skillsDialog) -------------------
function createSkillsBrowser(opts) {
  const { list, detail, pinBox, note, filter, task, openEditor } = opts;
  let rows = [];
  let matchNames = [];
  let openName = null;
  // WP-9802 tier helpers: the backend may not send tier fields yet, so every
  // read is defensive and a legacy row still renders as plain Active.
  function tierReason(r) { return String((r && r.reason) || '').trim(); }
  function tierBadge(r) {
    const state = String((r && r.state) || '').toLowerCase();
    if (r && r.overridden) {
      return { cls: 'act', text: PDC.t('gui.skills.badge_override', null, 'Active (override)'), reason: tierReason(r) };
    }
    if (state === 'compact') {
      return { cls: '', text: PDC.t('gui.skills.badge_compact', null, 'Compact variant'), reason: tierReason(r) };
    }
    if (state === 'gated' || (state !== 'active' && r && r.active === false)) {
      const reason = tierReason(r);
      return {
        cls: 'warn',
        text: reason ? PDC.t('gui.skills.badge_gated', { reason: reason }, 'Gated \u2014 ' + reason)
                     : PDC.t('gui.skills.badge_gated_short', null, 'Gated'),
        reason: reason,
      };
    }
    return { cls: 'act', text: PDC.t('gui.skills.badge_active', null, 'Active'), reason: tierReason(r) };
  }
  function overrideTooltip() {
    return PDC.t('gui.skills.override_tooltip', null,
      'Only this session (or the selected profile view): nothing is written to your config or the skill.');
  }
  function activeProfile() {
    const s = S.status || {};
    return String(s.profile || s.default_profile || '').trim();
  }
  function profileTooltip() {
    const prof = activeProfile();
    return PDC.t('gui.skills.profile_tooltip', { profile: prof },
      'Persists only to profile \u201c' + prof + '\u201d: no other profile, session or global setting is changed.');
  }
  function applyOverrideResult(j, enable) {
    if (!j.ok) { PDC.toast(j.detail || PDC.t('gui.skills.override_fail', null, 'Could not set the skill override.'), true); return false; }
    rows = j.skills || rows;
    paintList(); paintPins();
    if (openName) { const fresh = rows.find((x) => x.name === openName); if (fresh) showDetail(fresh); }
    return true;
  }
  function setOverride(r, enable) {
    const run = () => {
      const payload = { name: r.name, enable: !!enable, session: true };
      const prof = activeProfile();
      if (prof) payload.profile = prof;
      PDC.api('/api/skills/override', payload).then((j) => {
        if (applyOverrideResult(j, enable)) {
          PDC.toast(PDC.t(enable ? 'gui.skills.override_toast_on' : 'gui.skills.override_toast_off',
            { name: r.name }, enable ? '\u201c' + r.name + '\u201d is active for this session (override).'
                                     : 'Override cleared for \u201c' + r.name + '\u201d.'));
        }
      }, () => PDC.toast(PDC.t('gui.skills.server_fail', null, 'The GUI server did not answer.'), true));
    };
    if (!enable) { run(); return; }
    PDC.confirm(PDC.t('gui.skills.override_confirm', { name: r.name },
      'Enable \u201c' + r.name + '\u201d for this session only? Overrides live in the current session and write nothing to your config or the skill.'),
      PDC.t('gui.skills.override_confirm_ok', null, 'Enable anyway'), false).then((ok) => { if (ok) run(); });
  }
  function setProfileOverride(r, enable) {
    const prof = activeProfile();
    if (!prof) return;
    // Keep the vars object outside the PDC.t(...) argument list: a literal
    // with two properties would confuse the i18n key audit's naive splitter.
    const nameVars = { name: r.name, profile: prof };
    const run = () => {
      // session:false: the backend persists skill_overrides strictly inside
      // [profiles.<prof>] — never a sibling profile or the global config.
      PDC.api('/api/skills/override', { name: r.name, enable: !!enable, session: false, profile: prof }).then((j) => {
        if (applyOverrideResult(j, enable)) {
          PDC.toast(PDC.t(enable ? 'gui.skills.profile_toast_on' : 'gui.skills.profile_toast_off',
            nameVars,
            enable ? '\u201c' + r.name + '\u201d is enabled for profile \u201c' + prof + '\u201d.'
                   : 'Profile override cleared for \u201c' + r.name + '\u201d on \u201c' + prof + '\u201d.'));
        }
      }, () => PDC.toast(PDC.t('gui.skills.server_fail', null, 'The GUI server did not answer.'), true));
    };
    if (!enable) { run(); return; }
    PDC.confirm(PDC.t('gui.skills.profile_confirm', nameVars,
      'Enable \u201c' + r.name + '\u201d for profile \u201c' + prof + '\u201d? This writes the override only into that profile; sibling profiles and your global config are untouched.'),
      PDC.t('gui.skills.profile_confirm_ok', null, 'Enable for profile'), false).then((ok) => { if (ok) run(); });
  }
  function skillRef(name) { return 'skill:' + name; }
  function isSkillPinned(name) { return S.pinned.some((p) => p.insert === skillRef(name)); }
  function skillGated(r) {
    return !!(r && (r.state === 'gated' || r.active === false) && !r.overridden);
  }
  function pinSkill(r) {
    // WP-9802: a gated skill contributes zero prompt tokens and its body is
    // never injected; refuse pinning instead of feeding an ERROR stub forward.
    if (skillGated(r)) {
      PDC.toast(tierBadge(r).reason || PDC.t('gui.skills.badge_gated_short', null, 'Gated'), true);
      return;
    }
    if (!isSkillPinned(r.name)) {
      S.pinned.push({
        kind: 'skill', label: r.name, insert: skillRef(r.name), skillName: r.name,
        detail: (r.scope || 'skill') + ' skill: ' + (r.description || ''),
      });
    }
    emit(); paintPins(); paintList();
    PDC.toast('Skill \u201c' + r.name + '\u201d will be injected into the next task.');
  }
  function unpinSkill(name) {
    S.pinned = S.pinned.filter((p) => p.insert !== skillRef(name));
    emit(); paintPins(); paintList();
    PDC.toast('Removed \u201c' + name + '\u201d from the next task.');
  }
  function paintPins() {
    clear(pinBox);
    const pins = S.pinned.filter((p) => String(p.insert || '').indexOf('skill:') === 0);
    if (!pins.length) return;
    const box = h('div', { class: 'note-box', style: 'margin:6px 0' },
      h('div', { class: 'row' },
        h('b', { text: 'Pinned for the next task' }),
        h('span', { class: 'grow muted small-text', text: 'full checklist body, injected through the pinned-context block' }),
        h('button', { class: 'ghost small', text: 'Clear skills', onclick: () => {
          S.pinned = S.pinned.filter((p) => String(p.insert || '').indexOf('skill:') !== 0);
          emit(); paintPins(); paintList();
        } })));
    pins.forEach((p) => {
      const name = p.skillName || p.label;
      const row = rows.find((x) => x.name === name) || {};
      const chars = (row.body || '').length;
      box.appendChild(h('div', { class: 'row small-text', style: 'padding:2px 0' },
        h('span', { class: 'tag', text: row.scope || 'skill' }),
        h('b', { text: name }),
        h('span', { class: 'grow muted', text: (row.description || '') + (chars ? ' \u00b7 ' + chars + ' chars' : '') }),
        h('button', { class: 'ghost small danger', text: 'Remove', onclick: () => unpinSkill(name) })));
    });
    pinBox.appendChild(box);
  }
  function previewMatches() {
    const t = (task.value || '').trim();
    if (!t) { matchNames = []; note.textContent = ''; paintList(); return; }
    PDC.api('/api/skills?task=' + encodeURIComponent(t)).then((j) => {
      if (!j.ok) { PDC.toast(j.detail || 'could not preview matches', true); return; }
      matchNames = (j.matches || []).map((m) => m.name);
      note.textContent = matchNames.length
        ? 'This task injects: ' + matchNames.join(', ') + ' (top 2 matches, \u22641,200 chars of checklist).'
        : 'No skill triggers match this task.';
      paintList();
    });
  }
  function paintList() {
    clear(list);
    const needle = (filter.value || '').trim().toLowerCase();
    // The filter also matches tier gating text, so "tier 2" or a reason
    // fragment finds the gated skills it describes.
    const shown = rows.filter((r) => {
      if (!needle) return true;
      const tier = tierBadge(r);
      return r.name.indexOf(needle) >= 0
        || (r.description || '').toLowerCase().indexOf(needle) >= 0
        || tier.text.toLowerCase().indexOf(needle) >= 0
        || (tier.reason || '').toLowerCase().indexOf(needle) >= 0;
    });
    if (!shown.length) { list.appendChild(h('div', { class: 'tip', text: 'No skills match the filter.' })); return; }
    shown.forEach((r) => {
      const matched = matchNames.indexOf(r.name) >= 0;
      const custom = r.scope !== 'bundled';
      const pinned = isSkillPinned(r.name);
      const tier = tierBadge(r);
      list.appendChild(h('div', { class: 'row small-text', style: 'padding:3px 0;cursor:pointer', onclick: () => showDetail(r) },
        h('span', { class: 'tag' + (matched ? ' act' : ''), text: r.scope }),
        h('b', { text: r.name, style: 'min-width:200px' }),
        h('span', { class: 'tag ' + tier.cls, text: tier.text, title: tier.reason || overrideTooltip() }),
        matched ? h('span', { class: 'tag act', text: 'matches task' }) : null,
        h('span', { class: 'grow muted', text: r.description }),
        tier.cls === 'warn' ? h('button', { class: 'ghost small', text: PDC.t('gui.skills.enable_anyway', null, 'Enable anyway (this session)'), title: overrideTooltip(),
          onclick: (e) => { e.stopPropagation(); setOverride(r, true); } }) : null,
        (r.overridden && r.session_overridden !== false) ? h('button', { class: 'ghost small', text: PDC.t('gui.skills.disable_override', null, 'Disable override (this session)'), title: overrideTooltip(),
          onclick: (e) => { e.stopPropagation(); setOverride(r, false); } }) : null,
        r.profile_overridden ? h('button', { class: 'ghost small', text: PDC.t('gui.skills.clear_profile_override', null, 'Clear profile override'), title: profileTooltip(),
          onclick: (e) => { e.stopPropagation(); setProfileOverride(r, false); } }) : null,
        (pinned || !skillGated(r)) ? h('button', { class: pinned ? 'ghost small' : 'primary small', text: pinned ? 'Pinned for next task' : 'Use in next task',
          title: skillGated(r) ? (tierBadge(r).reason || '') : null,
          onclick: (e) => { e.stopPropagation(); if (pinned) unpinSkill(r.name); else pinSkill(r); } }) : null,
        custom ? h('button', { class: 'ghost small', text: 'Edit', onclick: (e) => { e.stopPropagation(); openEditor(r); } }) : null,
        custom ? h('button', { class: 'ghost small danger', text: 'Delete', onclick: (e) => {
          e.stopPropagation();
          PDC.confirm('Delete the ' + r.scope + ' skill \u201c' + r.name + '\u201d?', 'Delete', true).then((ok) => {
            if (!ok) return;
            PDC.api('/api/skills/delete', { name: r.name, scope: r.scope }).then((j) => {
              if (!j.ok) { PDC.toast(j.detail || 'could not delete', true); return; }
              PDC.toast('Skill deleted.'); rows = j.skills || []; paintList(); PDC.clear(detail);
            });
          });
        } }) : null));
    });
  }
  function showDetail(r) {
    clear(detail);
    openName = r.name;
    const pinned = isSkillPinned(r.name);
    const tier = tierBadge(r);
    detail.appendChild(h('div', { class: 'note-box', style: 'margin-top:10px' },
      h('div', { class: 'row' },
        h('b', { text: r.name }), h('span', { class: 'tag', text: r.scope }),
        h('span', { class: 'muted small-text grow', text: r.source || '' }),
        (pinned || !skillGated(r)) ? h('button', { class: pinned ? 'ghost small' : 'primary small', text: pinned ? 'Pinned for next task' : 'Use in next task',
          title: skillGated(r) ? (tierBadge(r).reason || '') : null,
          onclick: () => { if (pinned) unpinSkill(r.name); else pinSkill(r); } }) : null),
      h('div', { class: 'row small-text', style: 'margin:4px 0' },
        h('span', { class: 'tag ' + tier.cls, text: tier.text }),
        tier.reason ? h('span', { class: 'muted small-text', text: tier.reason }) : null,
        r.compact_available ? h('span', { class: 'muted small-text', text: PDC.t('gui.skills.compact_available', null, 'A compact variant fits the current model tier.') }) : null),
      (() => {
        const prof = activeProfile();
        const sessionOverridden = !!r.overridden && r.session_overridden !== false;
        const sessionBtn = sessionOverridden
          ? h('button', { class: 'ghost small', text: PDC.t('gui.skills.disable_override', null, 'Disable override (this session)'), title: overrideTooltip(),
              onclick: () => setOverride(r, false) })
          : (tier.cls === 'warn'
              ? h('button', { class: 'primary small', text: PDC.t('gui.skills.enable_anyway', null, 'Enable anyway (this session)'), title: overrideTooltip(),
                  onclick: () => setOverride(r, true) })
              : null);
        const profileBtn = prof
          ? (r.profile_overridden
              ? h('button', { class: 'ghost small', text: PDC.t('gui.skills.clear_profile_override', null, 'Clear profile override'), title: profileTooltip(),
                  onclick: () => setProfileOverride(r, false) })
              : ((tier.cls === 'warn' || r.overridden)
                  ? h('button', { class: 'ghost small', text: PDC.t('gui.skills.enable_profile', null, 'Enable for this profile'), title: profileTooltip(),
                      onclick: () => setProfileOverride(r, true) })
                  : null))
          : null;
        return (sessionBtn || profileBtn)
          ? h('div', { class: 'row', style: 'margin:6px 0' }, sessionBtn, profileBtn)
          : null;
      })(),
      h('div', { class: 'small-text', style: 'margin:4px 0', text: 'triggers: ' + ((r.triggers || []).join(', ') || '(none)') }),
      h('pre', { class: 'diffwrap', style: 'max-height:26vh;overflow:auto;margin:0;white-space:pre-wrap', text: r.body || '' })));
  }
  function setRows(next) { rows = next || []; paintList(); }
  return { paintPins, previewMatches, paintList, setRows };
}


// ---- WP-9904: project recipes (rationale memory) ----------------------------
// Every read is defensive: the parallel backend slice may not be present yet,
// in which case the panel renders one quiet line instead of an error popup.
function recipeStatusBadge(status) {
  const s = String(status || 'active').toLowerCase();
  if (s === 'stale') return { cls: 'warn', text: PDC.t('gui.recipes.badge_stale', null, 'Stale') };
  if (s === 'retired' || s === 'contradicted') return { cls: '', text: PDC.t('gui.recipes.badge_retired', null, 'Retired') };
  return { cls: 'act', text: PDC.t('gui.recipes.badge_active', null, 'Active') };
}

function recipesFieldRow(label, value) {
  const text = value === null || value === undefined ? '' : String(value);
  if (!text.trim()) return null;
  return h('div', { class: 'row small-text', style: 'padding:1px 0' },
    h('span', { class: 'tag', text: label }),
    h('span', { class: 'grow', text: text }));
}

function recipesListRow(r, onChanged) {
  const id = String(r.id || r.recipe_id || r.name || '');
  const status = recipeStatusBadge(r.status);
  const stale = String(r.status || 'active').toLowerCase() !== 'active';
  const parts = [
    h('div', { class: 'row' },
      h('b', { text: id }),
      h('span', { class: 'tag', text: 'v' + (r.version == null ? '?' : r.version) }),
      h('span', { class: 'tag ' + status.cls, text: status.text }),
      r.model_tier ? h('span', { class: 'muted small-text', text: r.model_tier + (r.model_version ? ' \u00b7 ' + r.model_version : '') }) : null,
      h('span', { class: 'grow' }),
      h('button', { class: 'ghost small', text: PDC.t('gui.recipes.verify_btn', null, 'Verify'),
        onclick: () => {
          PDC.api('/api/recipes', { action: 'verify', recipe_id: id }).then((j) => {
            if (!j.ok) { PDC.toast(j.detail || PDC.t('gui.recipes.verify_fail', null, 'Verification failed.'), true); return; }
            PDC.toast(PDC.t('gui.recipes.verify_toast', { id: id }, 'Recipe \u201c' + id + '\u201d verified.'));
            if (onChanged) onChanged();
          }, () => PDC.toast(PDC.t('gui.recipes.server_fail', null, 'The GUI server did not answer.'), true));
        } }),
      stale ? null : h('button', { class: 'ghost small danger', text: PDC.t('gui.recipes.retire_btn', null, 'Retire'),
        onclick: () => recipesRetireDialog(id, onChanged) })),
  ];
  const fields = [
    recipesFieldRow(PDC.t('gui.recipes.field_problem', null, 'problem'), r.problem),
    recipesFieldRow(PDC.t('gui.recipes.field_fix', null, 'fix'), r.fix),
    recipesFieldRow(PDC.t('gui.recipes.field_rationale', null, 'verification'), r.verification_rationale || r.rationale),
    recipesFieldRow(PDC.t('gui.recipes.field_prereq', null, 'prerequisites'), (r.prerequisites || []).join(', ')),
    recipesFieldRow(PDC.t('gui.recipes.field_scope', null, 'scope'), (r.scope || []).join(', ')),
    recipesFieldRow(PDC.t('gui.recipes.field_source_sha', null, 'source_sha'), r.source_sha),
    recipesFieldRow(PDC.t('gui.recipes.field_rollback', null, 'rollback_ref'), r.rollback_ref),
  ].filter(Boolean);
  return h('div', { class: 'note-box' + (stale ? ' muted' : ''), style: 'margin:6px 0' + (stale ? ';opacity:0.75' : '') },
    parts.concat(fields));
}

function recipesRetireDialog(id, onChanged) {
  const reasonIn = h('textarea', { rows: 3, spellcheck: false, style: 'width:100%',
    placeholder: PDC.t('gui.recipes.retire_ph', null, 'what contradicted this recipe? (e.g. the fix no longer reproduces)') });
  const m = PDC.modal(PDC.t('gui.recipes.retire_title', null, 'Retire recipe') + ' \u201c' + id + '\u201d',
    h('div', {}, reasonIn),
    [{ label: PDC.t('common.cancel', null, 'Cancel') },
     { label: PDC.t('gui.recipes.retire_ok', null, 'Retire'), primary: true, onclick: () => {
       const reason = (reasonIn.value || '').trim();
       if (!reason) { PDC.toast(PDC.t('gui.recipes.retire_need_reason', null, 'A reason is required to retire a recipe.'), true); return; }
       PDC.api('/api/recipes', { action: 'retire', recipe_id: id, reason: reason }).then((j) => {
         if (!j.ok) { PDC.toast(j.detail || PDC.t('gui.recipes.retire_fail', null, 'Could not retire the recipe.'), true); return; }
         PDC.toast(PDC.t('gui.recipes.retire_toast', { id: id }, 'Recipe \u201c' + id + '\u201d retired.'));
         m.close();
         if (onChanged) onChanged();
       }, () => PDC.toast(PDC.t('gui.recipes.server_fail', null, 'The GUI server did not answer.'), true));
     } }],
    { narrow: true });
  setTimeout(() => { reasonIn.focus(); }, 30);
}

// One shared builder so the Skills modal section and the standalone palette
// dialog render exactly the same panel.
function buildRecipesPanel() {
  const box = h('div', { style: 'margin-top:12px' });
  const summary = h('span', { class: 'muted small-text grow' });
  const list = h('div', {});
  const formBox = h('div', {});
  const reload = () => {
    clear(list);
    list.appendChild(h('div', { class: 'muted small-text', text: PDC.t('gui.recipes.loading', null, 'Loading project recipes\u2026') }));
    PDC.api('/api/recipes').then((j) => {
      clear(list);
      if (j._status === 404 || (j._status >= 400 && !j.ok)) {
        summary.textContent = '';
        list.appendChild(h('div', { class: 'muted small-text', text: j.detail || PDC.t('gui.recipes.unavailable', null, 'Project recipes are not available in this build yet.') }));
        return;
      }
      const recipes = j.recipes || [];
      const s = j.summary || {};
      summary.textContent = Object.keys(s).map((k) => k + ': ' + s[k]).join(' \u00b7 ');
      if (!recipes.length) {
        list.appendChild(h('div', { class: 'tip', text: PDC.t('gui.recipes.empty', null, 'No project recipes yet: promote a verified fix below after a repair is confirmed.') }));
        return;
      }
      recipes.slice(0, 50).forEach((r) => list.appendChild(recipesListRow(r, reload)));
      if (recipes.length > 50) list.appendChild(h('div', { class: 'muted small-text', text: PDC.t('gui.recipes.truncated', { n: recipes.length - 50 }, '+ ' + (recipes.length - 50) + ' more not shown.') }));
    }, () => { clear(list); summary.textContent = ''; list.appendChild(h('div', { class: 'muted small-text', text: PDC.t('gui.recipes.server_fail', null, 'The GUI server did not answer.') })); });
  };
  const promoteToggle = h('button', { class: 'ghost small', text: PDC.t('gui.recipes.promote_toggle', null, '+ Promote verified fix'), onclick: () => {
    formBox.hidden = !formBox.hidden;
    if (!formBox.hidden) { clear(formBox); formBox.appendChild(recipesPromoteForm(() => { formBox.hidden = true; reload(); })); formBox.querySelector('textarea, input').focus(); }
  } });
  const refreshBtn = h('button', { class: 'ghost small', text: PDC.t('gui.recipes.refresh_btn', null, 'Refresh'), onclick: reload });
  const mkInp = (ph) => h('input', { type: 'text', class: 'grow', spellcheck: false, placeholder: ph });
  function recipesPromoteForm(onDone) {
    const problem = h('textarea', { rows: 2, spellcheck: false, style: 'width:100%', placeholder: PDC.t('gui.recipes.promote_problem', null, 'problem: what went wrong (symptom, not guess)') });
    const fix = h('textarea', { rows: 2, spellcheck: false, style: 'width:100%', placeholder: PDC.t('gui.recipes.promote_fix', null, 'fix: what actually resolved it') });
    const rationale = h('textarea', { rows: 2, spellcheck: false, style: 'width:100%', placeholder: PDC.t('gui.recipes.promote_rationale', null, 'verification rationale: how you know the fix works') });
    const tier = mkInp(PDC.t('gui.recipes.promote_tier', null, 'model tier (optional, e.g. small / mid / large)'));
    const version = mkInp(PDC.t('gui.recipes.promote_version', null, 'model version (optional)'));
    const prereq = mkInp(PDC.t('gui.recipes.promote_prereq', null, 'prerequisites, comma-separated (optional)'));
    const scope = mkInp(PDC.t('gui.recipes.promote_scope', null, 'scope, comma-separated (optional)'));
    const files = mkInp(PDC.t('gui.recipes.promote_files', null, 'source files, comma-separated (optional)'));
    const sha = mkInp(PDC.t('gui.recipes.promote_sha', null, 'source sha (optional)'));
    const rollback = mkInp(PDC.t('gui.recipes.promote_rollback', null, 'rollback ref (optional)'));
    const submit = h('button', { class: 'primary', text: PDC.t('gui.recipes.promote_submit', null, 'Promote recipe'), onclick: () => {
      const payload = { action: 'promote',
        problem: problem.value.trim(), fix: fix.value.trim(),
        verification_rationale: rationale.value.trim(),
        model_tier: tier.value.trim(), model_version: version.value.trim(),
        prerequisites: prereq.value, scope: scope.value,
        target_files: files.value, source_sha: sha.value.trim(),
        rollback_ref: rollback.value.trim() };
      PDC.api('/api/recipes', payload).then((j) => {
        if (!j.ok) { PDC.toast(j.detail || PDC.t('gui.recipes.promote_fail', null, 'Could not promote the recipe.'), true); return; }
        PDC.toast(PDC.t('gui.recipes.promote_toast', null, 'Recipe promoted.'));
        if (onDone) onDone();
      }, () => PDC.toast(PDC.t('gui.recipes.server_fail', null, 'The GUI server did not answer.'), true));
    } });
    return h('div', { class: 'note-box', style: 'margin:8px 0' },
      h('b', { text: PDC.t('gui.recipes.promote_title', null, 'Promote a verified fix') }),
      h('div', { class: 'form', style: 'margin-top:6px' },
        h('label', { text: PDC.t('gui.recipes.promote_problem_label', null, 'Problem') }), problem,
        h('label', { text: PDC.t('gui.recipes.promote_fix_label', null, 'Fix') }), fix,
        h('label', { text: PDC.t('gui.recipes.promote_rationale_label', null, 'Verification rationale') }), rationale,
        h('label', { text: PDC.t('gui.recipes.promote_meta_label', null, 'Model tier / version (optional)') }),
        h('div', { class: 'row' }, tier, version),
        h('label', { text: PDC.t('gui.recipes.promote_prereq_label', null, 'Prerequisites') }), prereq,
        h('label', { text: PDC.t('gui.recipes.promote_scope_label', null, 'Scope') }), scope,
        h('label', { text: PDC.t('gui.recipes.promote_files_label', null, 'Source files') }), files,
        h('div', { class: 'row' }, sha, rollback),
        h('div', { class: 'row', style: 'margin-top:8px' },
          h('span', { class: 'grow' }), submit)));
  }
  box.appendChild(h('div', { class: 'row', style: 'margin:10px 0 6px' },
    h('b', { text: PDC.t('gui.recipes.section', null, 'Project recipes (rationale memory)') }),
    summary, refreshBtn, promoteToggle));
  box.appendChild(list);
  box.appendChild(formBox);
  reload();
  return box;
}

// A standalone palette entry reuses the same panel in its own modal.
function openRecipesDialog() {
  if (!_needRoot()) return;
  PDC.modal(PDC.t('gui.recipes.dialog_title', null, 'Project recipes (rationale memory)'),
    buildRecipesPanel(), [{ label: PDC.t('common.close', null, 'Close') }], { wide: true });
}

// ---- WP-9904: rules -> deterministic sensors --------------------------------
function sensorResultLine(rep) {
  const passed = rep && (rep.passed === true || rep.ok === true);
  const failed = rep && (rep.passed === false || (rep.ok === false && rep.passed !== undefined));
  const reason = String((rep && (rep.reason || rep.detail || rep.output)) || '').trim();
  const cls = passed ? 'act' : (failed ? 'danger' : 'warn');
  const text = passed ? PDC.t('gui.sensors.pass', null, 'pass')
    : (failed ? PDC.t('gui.sensors.fail', null, 'FAIL (fail-closed)') : PDC.t('gui.sensors.unknown', null, 'unknown'));
  return { cls, text, reason, failed };
}

function openSensorsDialog() {
  if (!_needRoot()) return;
  const note = h('div', { class: 'muted small-text' });
  const candList = h('div', {});
  const sensorList = h('div', {});
  const loadSensors = () => {
    clear(sensorList);
    sensorList.appendChild(h('div', { class: 'muted small-text', text: PDC.t('gui.sensors.loading', null, 'Loading sensor registry\u2026') }));
    PDC.api('/api/sensors').then((j) => {
      clear(sensorList);
      if (j._status >= 400 && !j.ok) {
        sensorList.appendChild(h('div', { class: 'muted small-text', text: j.detail || PDC.t('gui.sensors.unavailable', null, 'Sensors are not available in this build yet.') }));
        return;
      }
      const sensors = j.sensors || [];
      if (!sensors.length) { sensorList.appendChild(h('div', { class: 'tip', text: PDC.t('gui.sensors.none', null, 'No sensors yet: promote a mechanical rule above.') })); return; }
      const runAll = h('button', { class: 'ghost small', text: PDC.t('gui.sensors.run_all', null, 'Run all'), onclick: () => {
        runAll.disabled = true;
        PDC.api('/api/sensors/run', {}).then((j2) => {
          runAll.disabled = false;
          if (!j2.ok) { PDC.toast(j2.detail || PDC.t('gui.sensors.run_fail', null, 'Sensor run failed.'), true); return; }
          loadSensors();
        }, () => { runAll.disabled = false; PDC.toast(PDC.t('gui.sensors.server_fail', null, 'The GUI server did not answer.'), true); });
      } });
      sensorList.appendChild(h('div', { class: 'row', style: 'margin:4px 0' },
        h('b', { text: PDC.t('gui.sensors.registry', null, 'Sensor registry') }), h('span', { class: 'grow' }), runAll));
      sensors.forEach((s) => {
        const id = String(s.id || s.sensor_id || s.name || '');
        const kind = String(s.kind || s.type || '');
        const runBtn = h('button', { class: 'primary small', text: PDC.t('gui.sensors.run_btn', null, 'Run'), onclick: () => {
          runBtn.disabled = true; runBtn.textContent = PDC.t('gui.sensors.running', null, 'Running\u2026');
          PDC.api('/api/sensors/run', { id: id }).then((j2) => {
            runBtn.disabled = false; runBtn.textContent = PDC.t('gui.sensors.run_btn', null, 'Run');
            if (!j2.ok) { PDC.toast(j2.detail || PDC.t('gui.sensors.run_fail', null, 'Sensor run failed.'), true); return; }
            const rep = j2.report || j2;
            const line = sensorResultLine(rep);
            const old = sensorList.querySelector('[data-sensor-result="' + id + '"]');
            if (old) old.remove();
            sensorList.appendChild(h('div', { class: 'row small-text', 'data-sensor-result': id },
              h('span', { class: 'tag ' + (line.failed ? 'warn' : line.cls), text: (id + ' \u00b7 ') + line.text }),
              line.reason ? h('span', { class: 'grow muted', text: line.reason }) : h('span', { class: 'grow' })));
            if (line.failed) PDC.toast(PDC.t('gui.sensors.fail_toast', { id: id }, 'Sensor \u201c' + id + '\u201d failed (fail-closed).'), true);
          }, () => { runBtn.disabled = false; runBtn.textContent = PDC.t('gui.sensors.run_btn', null, 'Run'); PDC.toast(PDC.t('gui.sensors.server_fail', null, 'The GUI server did not answer.'), true); });
        } });
        sensorList.appendChild(h('div', { class: 'row small-text', style: 'padding:2px 0' },
          h('span', { class: 'tag', text: kind || 'sensor' }),
          h('b', { text: id, style: 'min-width:140px' }),
          h('span', { class: 'grow muted ellip', text: String(s.command || s.rule || '') }),
          runBtn));
      });
    }, () => { clear(sensorList); sensorList.appendChild(h('div', { class: 'muted small-text', text: PDC.t('gui.sensors.server_fail', null, 'The GUI server did not answer.') })); });
  };
  const loadCandidates = () => {
    clear(candList);
    candList.appendChild(h('div', { class: 'muted small-text', text: PDC.t('gui.sensors.candidates_loading', null, 'Loading rule candidates\u2026') }));
    PDC.api('/api/rules/sensor-candidates').then((j) => {
      clear(candList);
      if (j._status >= 400 && !j.ok) {
        candList.appendChild(h('div', { class: 'muted small-text', text: j.detail || PDC.t('gui.sensors.candidates_unavailable', null, 'Sensor candidates are not available in this build yet.') }));
        return;
      }
      const cands = j.candidates || [];
      if (!cands.length) { candList.appendChild(h('div', { class: 'tip', text: PDC.t('gui.sensors.candidates_none', null, 'No mechanically checkable rules found in .pedacito/rules.md.') })); return; }
      cands.forEach((c) => {
        const ruleId = String(c.id || c.rule_id || '');
        const ruleText = String(c.rule || c.text || c.rule_text || (typeof c === 'string' ? c : ''));
        const kindSel = h('select', {}, ['pytest', 'ruff', 'typecheck'].map((k) => h('option', { value: k, text: k })));
        if (c.suggested_kind || c.kind) kindSel.value = String(c.suggested_kind || c.kind);
        if (kindSel.selectedIndex < 0) kindSel.selectedIndex = 0;
        const dryChk = h('input', { type: 'checkbox' });
        const rmChk = h('input', { type: 'checkbox' });
        candList.appendChild(h('div', { class: 'note-box', style: 'margin:4px 0' },
          h('div', { class: 'row small-text' },
            ruleId ? h('span', { class: 'tag', text: ruleId }) : null,
            h('span', { class: 'grow', text: ruleText })),
          h('div', { class: 'row small-text', style: 'margin-top:4px' },
            kindSel,
            h('label', { class: 'chk', title: PDC.t('gui.sensors.dry_run_title', null, 'Preview the sensor without writing it') }, dryChk, PDC.t('gui.sensors.dry_run', null, 'dry-run')),
            h('label', { class: 'chk', title: PDC.t('gui.sensors.remove_title', null, 'Also remove the rule text from rules.md after promotion') }, rmChk, PDC.t('gui.sensors.remove_source', null, 'remove from rules.md')),
            h('span', { class: 'grow' }),
            h('button', { class: 'primary small', text: PDC.t('gui.sensors.promote_btn', null, 'Promote'), onclick: () => {
              const payload = { rule: ruleText, rule_id: ruleId, kind: kindSel.value,
                dry_run: dryChk.checked, remove_from_source: rmChk.checked };
              PDC.api('/api/rules/promote-sensor', payload).then((j2) => {
                if (!j2.ok) { PDC.toast(j2.detail || PDC.t('gui.sensors.promote_fail', null, 'Promotion refused.'), true); return; }
                if (payload.dry_run) PDC.toast(PDC.t('gui.sensors.dry_run_toast', null, 'Dry run ready \u2014 nothing was written. Uncheck dry-run to promote.'));
                else PDC.toast(PDC.t('gui.sensors.promote_toast', null, 'Rule promoted to a deterministic sensor.'));
                loadSensors();
              }, () => PDC.toast(PDC.t('gui.sensors.server_fail', null, 'The GUI server did not answer.'), true));
            } }))));
      });
      if (j.agents_brevity !== undefined) note.textContent = PDC.t('gui.sensors.brevity', { n: String(j.agents_brevity) }, 'AGENTS.md note kept concise (' + String(j.agents_brevity) + ' chars): sensors stay out of the prose.');
    }, () => { clear(candList); candList.appendChild(h('div', { class: 'muted small-text', text: PDC.t('gui.sensors.server_fail', null, 'The GUI server did not answer.') })); });
  };
  const body = h('div', {},
    h('div', { class: 'note-box' }, h('b', { text: PDC.t('gui.sensors.brevity_title', null, 'Keep AGENTS.md concise') }),
      h('div', { class: 'muted small-text', text: PDC.t('gui.sensors.brevity_note', null, 'Promoted sensors run deterministically outside the model; they are never pasted into AGENTS.md prose, so the brevity budget is untouched.') })),
    h('div', { class: 'row', style: 'margin:10px 0 4px' }, h('b', { text: PDC.t('gui.sensors.candidates_title', null, 'Promotable rules') })),
    candList,
    sensorList,
    note);
  PDC.modal(PDC.t('gui.sensors.dialog_title', null, 'Rules \u2192 deterministic sensors'), body,
    [{ label: PDC.t('common.close', null, 'Close') }], { wide: true });
  loadCandidates();
  loadSensors();
}

// ---- WP-9904: import with dry-run preview -----------------------------------
function importStatusTag(status) {
  const s = String(status || '').toLowerCase();
  if (s === 'create' || s === 'new') return { cls: 'act', text: PDC.t('gui.import.status_new', null, 'new') };
  if (s.indexOf('skip') === 0 || s === 'exists') return { cls: '', text: PDC.t('gui.import.status_exists', null, 'exists') };
  if (s.indexOf('conflict') >= 0) return { cls: 'warn', text: PDC.t('gui.import.status_conflict', null, 'conflict') };
  if (s.indexOf('unsupported') >= 0) return { cls: 'warn', text: PDC.t('gui.import.status_unsupported', null, 'unsupported') };
  if (s.indexOf('refus') >= 0 || s.indexOf('block') >= 0) return { cls: 'warn', text: PDC.t('gui.import.status_refused', null, 'refused') };
  return { cls: '', text: s || '?' };
}

function openImportDialog() {
  if (!_needRoot()) return;
  const pathIn = h('input', { type: 'text', class: 'grow mono', spellcheck: false,
    placeholder: PDC.t('gui.import.path_ph', null, 'path to the settings / rules file or folder (e.g. ~/.claude/CLAUDE.md)') });
  const kindSel = h('select', {}, ['auto', 'claude', 'opencode', 'pi', 'cursor', 'mcp'].map((k) => h('option', { value: k, text: k })));
  const conflictSel = h('select', {}, [
    h('option', { value: 'skip', text: PDC.t('gui.import.on_conflict_skip', null, 'skip') }),
    h('option', { value: 'overwrite', text: PDC.t('gui.import.on_conflict_overwrite', null, 'overwrite') }),
  ]);
  const out = h('div', {});
  const applyBtn = h('button', { class: 'primary', text: PDC.t('gui.import.apply_btn', null, 'Apply import\u2026'), disabled: true, onclick: () => applyNow() });
  const previewBtn = h('button', { text: PDC.t('gui.import.preview_btn', null, 'Preview'), onclick: previewNow });
  let lastPreview = null;
  const setBusy = (btn, on, label) => { btn.disabled = on; if (label) btn.textContent = label; };
  function previewNow() {
    lastPreview = null;
    applyBtn.disabled = true;
    clear(out);
    setBusy(previewBtn, true, PDC.t('gui.import.previewing', null, 'Previewing\u2026'));
    PDC.api('/api/import/preview', { path: pathIn.value.trim(), kind: kindSel.value }).then((j) => {
      setBusy(previewBtn, false, PDC.t('gui.import.preview_btn', null, 'Preview'));
      clear(out);
      if (j._status >= 400 && !j.ok) { out.appendChild(h('div', { class: 'muted small-text', text: j.detail || PDC.t('gui.import.preview_unavailable', null, 'Import preview is not available in this build yet.') })); return; }
      lastPreview = j;
      renderPreview(j);
      applyBtn.disabled = false;
    }, () => { setBusy(previewBtn, false, PDC.t('gui.import.preview_btn', null, 'Preview')); clear(out); out.appendChild(h('div', { class: 'muted small-text', text: PDC.t('gui.import.server_fail', null, 'The GUI server did not answer.') })); });
  }
  function renderPreview(j) {
    const items = Array.isArray(j.items) ? j.items : [];
    const conflicts = Array.isArray(j.conflicts) ? j.conflicts : [];
    const unsupported = Array.isArray(j.unsupported) ? j.unsupported : [];
    const refusedSecrets = Array.isArray(j.refused_secrets) ? j.refused_secrets : [];
    const refusedGrants = Array.isArray(j.refused_grants) ? j.refused_grants : [];
    const sum = j.summary || {};
    out.appendChild(h('div', { class: 'row small-text', style: 'margin:6px 0' },
      h('b', { text: PDC.t('gui.import.preview_title', null, 'Dry-run preview (nothing was written)') }),
      Object.keys(sum).length ? h('span', { class: 'grow muted', text: Object.keys(sum).map((k) => k + ': ' + sum[k]).join(' \u00b7 ') }) : h('span', { class: 'grow muted', text: items.length + ' items' })));
    if (!items.length && !conflicts.length && !unsupported.length && !refusedSecrets.length && !refusedGrants.length) {
      out.appendChild(h('div', { class: 'tip', text: PDC.t('gui.import.nothing', null, 'Nothing importable found for this path.') }));
      return;
    }
    items.slice(0, 80).forEach((it) => {
      const st = importStatusTag(it.status || it.action);
      const warns = [].concat(it.warnings || [], it.conflicts || []);
      out.appendChild(h('div', { class: 'row small-text', style: 'padding:2px 0' },
        h('span', { class: 'tag ' + st.cls, text: st.text }),
        h('b', { text: String(it.source || it.source_path || it.path || '') }),
        h('span', { class: 'tag', text: String(it.kind || '') }),
        h('span', { class: 'grow muted ellip', text: String(it.target || it.target_path || '') }),
        warns.length ? h('span', { class: 'muted', text: warns.join('; ') }) : null));
    });
    if (conflicts.length) {
      out.appendChild(h('div', { class: 'note-box', style: 'margin:6px 0' },
        h('b', { class: 'warn', text: PDC.t('gui.import.conflicts_title', null, 'Conflicts (kept on skip)') }),
        conflicts.slice(0, 20).map((c) => {
          const text = typeof c === 'string' ? c
            : String(c.source || c.source_path || c.path || '') +
              (c.target || c.target_path ? ' -> ' + String(c.target || c.target_path) : '') +
              (c.reason ? ' (' + c.reason + ')' : '');
          return h('div', { class: 'row small-text' }, h('span', { class: 'grow', text: text || JSON.stringify(c) }));
        })));
    }
    if (unsupported.length) {
      out.appendChild(h('div', { class: 'note-box', style: 'margin:6px 0' },
        h('b', { text: PDC.t('gui.import.unsupported_title', null, 'Unsupported settings (not imported)') }),
        unsupported.slice(0, 20).map((c) => {
          const e = (typeof c === 'object' && c) || {};
          const text = typeof c === 'string' ? c
            : [String(e.source || e.path || e.key || ''), String(e.reason || '')].filter(Boolean).join(' \u2014 ');
          return h('div', { class: 'row small-text' }, h('span', { class: 'grow', text: text || JSON.stringify(c) }));
        })));
    }
    if (refusedSecrets.length) {
      out.appendChild(h('div', { class: 'note-box', style: 'margin:6px 0;border:1px solid var(--warn,#b58900)' },
        h('b', { text: PDC.t('gui.import.secrets_title', null, '\u26A0 Refused secrets \u2014 these will NEVER be imported') }),
        refusedSecrets.slice(0, 20).map((c) => {
          const e = (typeof c === 'object' && c) || {};
          const label = String(e.field || e.key || e.name || 'secret');
          const where = String(e.source || e.path || '');
          const why = String(e.reason || '');
          const masked = String(e.preview || e.masked || e.value || '');
          return h('div', { class: 'row small-text' },
            h('span', { class: 'tag warn', text: label }),
            h('span', { class: 'grow muted ellip', text: [where, why].filter(Boolean).join(' \u2014 ') }),
            masked ? h('span', { class: 'mono', text: masked }) : null);
        }),
        refusedSecrets.length > 20 ? h('div', { class: 'muted small-text', text: PDC.t('gui.import.more_refused', { n: refusedSecrets.length - 20 }, '+ ' + (refusedSecrets.length - 20) + ' more refused entries.') }) : null,
        h('div', { class: 'muted small-text', text: PDC.t('gui.import.secrets_note', null, 'Only masked previews are shown; the real values stay in the source file.') })));
    }
    if (refusedGrants.length) {
      out.appendChild(h('div', { class: 'note-box', style: 'margin:6px 0;border:1px solid var(--warn,#b58900)' },
        h('b', { text: PDC.t('gui.import.grants_title', null, '\u26A0 Refused execution grants \u2014 these will NEVER be imported') }),
        refusedGrants.slice(0, 20).map((c) => {
          const e = (typeof c === 'object' && c) || {};
          const label = String(e.field || e.grant || (typeof c === 'string' ? c : 'grant'));
          const where = String(e.source || e.path || '');
          const value = e.value === undefined || e.value === null ? '' : ' = ' + e.value;
          return h('div', { class: 'row small-text' },
            h('span', { class: 'tag warn', text: label }),
            h('span', { class: 'grow muted', text: where }),
            value ? h('span', { class: 'mono', text: value }) : null);
        }),
        h('div', { class: 'muted small-text', text: PDC.t('gui.import.grants_note', null, 'allow_shell / allow_write / auto_route_allow_hosted and friends are execution permissions; import never carries them across.') })));
    }
  }
  function applyNow() {
    if (!lastPreview) { PDC.toast(PDC.t('gui.import.apply_needs_preview', null, 'Run the dry-run preview first.'), true); return; }
    PDC.confirm(PDC.t('gui.import.apply_confirm', null, 'Apply this import into the open project now? Conflicts are handled per the selector; refused secrets and grants are never imported.'),
      PDC.t('gui.import.apply_ok', null, 'Apply'), false).then((ok) => {
      if (!ok) return;
      setBusy(applyBtn, true, PDC.t('gui.import.applying', null, 'Applying\u2026'));
      PDC.api('/api/import/apply', { path: pathIn.value.trim(), kind: kindSel.value, on_conflict: conflictSel.value, preview: lastPreview }).then((j) => {
        setBusy(applyBtn, false, PDC.t('gui.import.apply_btn', null, 'Apply import\u2026'));
        if (!j.ok) { PDC.toast(j.detail || PDC.t('gui.import.apply_fail', null, 'Import failed.'), true); return; }
        const rollbackId = String(j.rollback_id || '');
        clear(out);
        out.appendChild(h('div', { class: 'note-box' },
          h('b', { text: PDC.t('gui.import.applied_title', null, 'Import applied') }),
          h('div', { class: 'row small-text', style: 'margin-top:4px' },
            h('span', { class: 'tag act', text: PDC.t('gui.import.applied_n', { n: j.applied != null ? j.applied : '?' }, 'applied: ' + (j.applied != null ? j.applied : '?')) }),
            h('span', { class: 'tag', text: PDC.t('gui.import.skipped_n', { n: j.skipped != null ? j.skipped : '?' }, 'skipped: ' + (j.skipped != null ? j.skipped : '?')) }),
            (j.refused ? h('span', { class: 'tag warn', text: PDC.t('gui.import.refused_n', { n: j.refused }, 'refused: ' + j.refused) }) : null),
            h('span', { class: 'grow' })),
          rollbackId ? h('div', { class: 'row small-text', style: 'margin-top:4px' },
            h('span', { class: 'tag', text: PDC.t('gui.import.rollback_id', null, 'rollback id') }),
            h('span', { class: 'mono', text: rollbackId })) : null));
        const rbIn = out.querySelector('input');
        if (rollbackId && rbIn) rbIn.value = rollbackId;
      }, () => { setBusy(applyBtn, false, PDC.t('gui.import.apply_btn', null, 'Apply import\u2026')); PDC.toast(PDC.t('gui.import.server_fail', null, 'The GUI server did not answer.'), true); });
    });
  }
  const rollbackIn = h('input', { type: 'text', class: 'grow mono', spellcheck: false, placeholder: PDC.t('gui.import.rollback_ph', null, 'rollback id (empty = latest snapshot)') });
  const rollbackBtn = h('button', { class: 'ghost', text: PDC.t('gui.import.rollback_btn', null, 'Rollback'), onclick: () => {
    setBusy(rollbackBtn, true);
    PDC.api('/api/import/rollback', { rollback_id: rollbackIn.value.trim() }).then((j) => {
      setBusy(rollbackBtn, false);
      if (!j.ok) { PDC.toast(j.detail || PDC.t('gui.import.rollback_fail', null, 'Rollback failed.'), true); return; }
      const restored = j.restored != null ? j.restored : (j.applied != null ? j.applied : '?');
      const removed = j.removed != null ? j.removed : '?';
      PDC.toast(PDC.t('gui.import.rollback_toast', { restored: restored, removed: removed }, 'Rollback done (restored ' + restored + ', removed ' + removed + ').'));
      clear(out);
      out.appendChild(h('div', { class: 'muted small-text', text: PDC.t('gui.import.rollback_done', { restored: restored, removed: removed }, 'Rollback complete: restored ' + restored + ' file(s), removed ' + removed + '.') }));
    }, () => { setBusy(rollbackBtn, false); PDC.toast(PDC.t('gui.import.server_fail', null, 'The GUI server did not answer.'), true); });
  } });
  const body = h('div', {},
    h('div', { class: 'row' }, pathIn, kindSel, previewBtn),
    h('div', { class: 'row', style: 'margin-top:8px' },
      h('label', { text: PDC.t('gui.import.on_conflict', null, 'On conflict') }), conflictSel,
      h('span', { class: 'grow' }), applyBtn),
    out,
    h('div', { class: 'row', style: 'margin-top:10px;border-top:1px solid var(--border,#444);padding-top:8px' },
      rollbackIn, rollbackBtn),
    h('div', { class: 'muted small-text', style: 'margin-top:4px', text: PDC.t('gui.import.note', null, 'Preview never writes. Secrets and execution grants (allow_shell, allow_write, auto_route_allow_hosted\u2026) are refused on every path.') }));
  PDC.modal(PDC.t('gui.import.dialog_title', null, 'Import with dry-run preview'), body,
    [{ label: PDC.t('common.close', null, 'Close') }], { wide: true });
  setTimeout(() => { pathIn.focus(); }, 30);
}



// ---- remote PWA pairing + CSRF rehydration ----------------------------------
function rehydrateRemote() {
  if (PDC.remote && PDC.remote.csrf) return Promise.resolve(true);
  if (lsGet('pedacito_remote_session', '') !== '1') return Promise.resolve(false);
  return PDC.api('/api/remote/status').then((j) => {
    if (j && j._status === 404) return true; // local server: remote mode inactive
    if (j && j.ok && j.authenticated && j.csrf) {
      PDC.remote = Object.assign({}, PDC.remote || {}, { csrf: j.csrf });
      if (!PDC.remote.token) PDC.remote.token = '';
      return true;
    }
    return false;
  }, () => false);
}

function initRemote() {
  if ('serviceWorker' in navigator &&
      (location.protocol === 'https:' ||
       ['localhost', '127.0.0.1', '::1'].includes(location.hostname))) {
    navigator.serviceWorker.register('/sw.js').catch(() => {});
  }
  const params = new URLSearchParams(location.search);
  const code = params.get('pair');
  let ready;
  if (code) {
    history.replaceState(null, '', location.pathname + location.hash);
    ready = PDC.api('/api/remote/pair', { code: code }).then((j) => {
      if (j && j.ok && j.token) {
        PDC.remote = { token: j.token, csrf: j.csrf || '' };
        lsSet('pedacito_remote_session', '1');
        PDC.toast(PDC.t('gui.remote.paired', null, 'Paired with the remote workspace.'));
        return true;
      }
      PDC.toast((j && j.detail) || 'Pairing failed', true);
      return false;
    }, () => {
      PDC.toast('Pairing failed', true);
      return false;
    });
  } else if (lsGet('pedacito_remote_session', '') === '1') {
    ready = rehydrateRemote();
  } else {
    ready = Promise.resolve(true);
  }
  window.addEventListener('online', () => { rehydrateRemote(); });
  window.addEventListener('focus', () => { rehydrateRemote(); });
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) rehydrateRemote();
  });
  return ready;
}


// ----------------------------------------------------------- ANSI terminal ----
function Term(el) {
  this.el = el; this.lines = []; this.cur = null; this.style = ''; this.fresh = false;
  this.max = 4000; this.raf = 0; this.follow = true; this.frag = null; this.newLine();
}
Term.prototype.newLine = function () {
  if (!this.el) return;
  const div = h('div', { class: 'tl' });
  if (this.frag) this.frag.appendChild(div);
  else this.el.appendChild(div);
  this.cur = div;
  this.lines.push(div);
  if (this.lines.length > this.max) { const old = this.lines.shift(); old.remove(); }
};
Term.prototype.span = function (text) {
  if (!text || !this.el) return;
  if (!this.cur) this.newLine();
  if (!this.cur) return;
  if (this.fresh) { clear(this.cur); this.fresh = false; }
  if (this.style) this.cur.appendChild(h('span', { class: this.style, text: text }));
  else this.cur.appendChild(document.createTextNode(text));
};
Term.prototype.sgr = function (codes) {
  let cls = [];
  if (!codes.length) codes = [0];
  codes.forEach((c) => {
    c = Number(c);
    if (c === 0) cls = [];
    else if (c === 1) cls.push('b');
    else if (c === 2) cls.push('dim');
    else if (c >= 30 && c <= 37) cls.push('c' + c);
    else if (c >= 90 && c <= 97) cls.push('c' + (c - 60));
  });
  this.style = cls.join(' ');
};
Term.prototype.write = function (text) {
  if (!this.el || !text) return;
  this.frag = document.createDocumentFragment();
  try {
    if (!this.cur) this.newLine();
    const re = /\x1b\[([0-9;?]*)([A-Za-z])|\r\n|\n|\r|\x1b[^[]/g;
    let last = 0, m;
    while ((m = re.exec(text))) {
      this.span(text.slice(last, m.index));
      last = m.index + m[0].length;
      if (m[2] === 'm') this.sgr(m[1] ? m[1].split(';') : []);
      else if (m[2] === 'K' || m[2] === 'J') { if (this.cur) clear(this.cur); }
      else if (m[0] === '\n' || m[0] === '\r\n') { this.newLine(); this.fresh = false; }
      else if (m[0] === '\r') this.fresh = true;
    }
    this.span(text.slice(last));
  } finally {
    this.el.appendChild(this.frag);
    this.frag = null;
  }
  this.schedule();
};
Term.prototype.schedule = function () {
  if (this.raf) return;
  this.raf = requestAnimationFrame(() => {
    this.raf = 0;
    if (this.follow && this.el) this.el.scrollTop = this.el.scrollHeight;
  });
};
Term.prototype.reset = function (text) {
  if (!this.el) return;
  if (text && text.length > 65536) text = text.slice(-65536);
  clear(this.el); this.lines = []; this.cur = null; this.style = ''; this.fresh = false; this.newLine();
  if (text) this.write(text);
};

function openSkillsDialog() {
  const body = h('div', {});
  const list = h('div', {});
  const detail = h('div', {});
  const editor = h('div', {});
  const note = h('div', { class: 'muted small-text' });
  const pinBox = h('div', {});
  const filter = h('input', {
    type: 'text', class: 'grow', spellcheck: false,
    placeholder: 'filter by name or description\u2026', oninput: () => { if (browser) browser.paintList(); },
  });
  const task = h('input', {
    type: 'text', class: 'grow', spellcheck: false,
    placeholder: 'type a task to preview which skills match (Enter)',
    onkeydown: (e) => { if (e.key === 'Enter') { if (browser) browser.previewMatches(); } },
  });
  const newBtn = h('button', { class: 'primary', text: '+ New Custom Skill', onclick: () => openEditor(null) });

  let browser = null;
  const nameInp = h('input', { type: 'text', class: 'grow', spellcheck: false, placeholder: 'slug, e.g. alpine-dark-mode' });
  const descInp = h('input', { type: 'text', class: 'grow', placeholder: 'one line: when to use this skill (also the draft prompt)' });
  const trigInp = h('input', { type: 'text', class: 'grow', spellcheck: false, placeholder: 'comma-separated keywords, e.g. alpine, dark mode, toggle' });
  const bodyInp = h('textarea', { rows: 7, spellcheck: false, style: 'width:100%', placeholder: 'the numbered checklist the model follows (prompt text, never executed)' });
  const draftBtn = h('button', { text: '\u2726 Auto-Draft from Description', onclick: () => {
    const prompt = (descInp.value || '').trim();
    if (!prompt) { PDC.toast('Describe what the skill should teach first.', true); return; }
    draftBtn.disabled = true; draftBtn.textContent = '\u2726 Drafting\u2026';
    PDC.api('/api/skills/draft', { prompt: prompt }).then((j) => {
      draftBtn.disabled = false; draftBtn.textContent = '\u2726 Auto-Draft from Description';
      if (!j.ok) { PDC.toast(j.detail || 'draft failed', true); return; }
      const d = j.draft || {};
      if (!nameInp.value.trim()) nameInp.value = d.name || '';
      descInp.value = d.description || descInp.value;
      trigInp.value = (d.triggers || []).join(', ');
      bodyInp.value = d.body || '';
      PDC.toast('Draft ready \u2014 review it, then save.');
    }, () => { draftBtn.disabled = false; draftBtn.textContent = '\u2726 Auto-Draft from Description'; PDC.toast('The GUI server did not answer.', true); });
  } });
  function save(scope) {
    const payload = { name: nameInp.value.trim(), description: descInp.value.trim(), triggers: trigInp.value, body: bodyInp.value, scope: scope };
    if (!payload.name) { PDC.toast('Give the skill a slug name.', true); return; }
    PDC.api('/api/skills', payload).then((j) => {
      if (!j.ok) { PDC.toast(j.detail || 'could not save', true); return; }
      PDC.toast('Saved \u201c' + payload.name + '\u201d to the ' + scope + ' library.');
      if (browser) browser.setRows(j.skills || []); PDC.clear(editor);
    });
  }
  function openEditor(r) {
    PDC.clear(editor);
    nameInp.value = r ? r.name : ''; descInp.value = r ? r.description : '';
    trigInp.value = r ? (r.triggers || []).join(', ') : ''; bodyInp.value = r ? r.body : '';
    editor.appendChild(h('div', { class: 'note-box', style: 'margin-top:10px' },
      h('b', { text: r ? 'Edit skill: ' + r.name : 'New custom skill' }),
      h('div', { class: 'form', style: 'margin-top:6px' },
        h('label', { text: 'Name (slug)' }), nameInp,
        h('label', { text: 'Description' }), descInp,
        h('label', { text: 'Triggers' }), trigInp,
        h('label', { text: 'Checklist body' }), bodyInp),
      h('div', { class: 'row', style: 'margin-top:8px' },
        draftBtn, h('span', { class: 'grow' }),
        h('button', { text: 'Cancel', onclick: () => PDC.clear(editor) }),
        h('button', { class: 'primary', text: 'Save to Project', title: S.status.root ? '' : 'No project open: saves into the scratchpad project', onclick: () => save('project') }),
        h('button', { class: 'primary', text: 'Save to Global', onclick: () => save('user') }))));
    nameInp.focus();
  }

  browser = createSkillsBrowser({
    list, detail, pinBox, note, filter, task,
    openEditor: (r) => openEditor(r),
  });
  body.appendChild(h('div', { class: 'row', style: 'margin-bottom:8px' }, filter, newBtn));
  body.appendChild(h('div', { class: 'row', style: 'margin-bottom:8px' }, task, h('button', { text: 'Preview matches', onclick: () => browser.previewMatches() })));
  body.appendChild(note); body.appendChild(pinBox); body.appendChild(list); body.appendChild(detail); body.appendChild(editor);
  // WP-9904: the rationale-memory panel rides inside the Skills modal, under
  // the skill library, with the same quiet, no-popup conventions.
  body.appendChild(buildRecipesPanel());
  browser.paintPins();
  PDC.modal('Skills library & creator', body, [{ label: 'Close' }], { wide: true });
  PDC.api('/api/skills').then((j) => {
    if (!j.ok) { note.textContent = j.detail || 'Could not load the skills library.'; return; }
    browser.setRows(j.skills || []); browser.paintPins();
  }, () => { note.textContent = 'The GUI server did not answer.'; });
}

function organizeProfiles(src, fallbackNames) {
  const s = src || S.status || {};
  const cal = s.calibration || {};
  const cat = (s.profile_catalog && typeof s.profile_catalog === 'object' && !Array.isArray(s.profile_catalog))
    ? s.profile_catalog : {};
  const pg = s.profile_groups || {};
  const allowed = Array.isArray(fallbackNames) ? new Set(fallbackNames) : null;
  const groups = { local: [], hosted: [], image: [] };
  const seen = new Set();
  ['local', 'hosted', 'image'].forEach((g) => {
    const arr = Array.isArray(pg[g]) ? pg[g] : [];
    arr.forEach((n) => {
      if (!n || seen.has(n) || (allowed && !allowed.has(n))) return;
      seen.add(n);
      groups[g].push(n);
    });
  });
  const rest = Array.isArray(fallbackNames) ? fallbackNames : (s.profiles || []);
  rest.forEach((n) => {
    if (!n || seen.has(n)) return;
    seen.add(n);
    const meta = cat[n] || cal[n] || {};
    if (meta.is_image_model) groups.image.push(n);
    else if (meta.is_hosted) groups.hosted.push(n);
    else groups.local.push(n);
  });
  return {
    groups,
    ordered: [].concat(groups.local, groups.hosted, groups.image),
    sort: (s.profile_prefs && s.profile_prefs.sort) || { local: 'manual', hosted: 'manual', image: 'manual' },
  };
}


const MODAL_FOCUSABLE = 'button:not(:disabled),[href],input:not(:disabled),select:not(:disabled),textarea:not(:disabled),[tabindex]:not([tabindex="-1"])';

function modalFocusables(box) {
  if (!box) return [];
  return Array.from(box.querySelectorAll(MODAL_FOCUSABLE)).filter((el) => {
    if (el.hidden || el.closest('[hidden]')) return false;
    const cs = typeof getComputedStyle === 'function' ? getComputedStyle(el) : null;
    return !cs || (cs.display !== 'none' && cs.visibility !== 'hidden');
  });
}

function syncModalChrome() {
  const stack = PDC.modalStack || [];
  // Prune entries whose overlay left the DOM without close() (direct removal
  // of a stale `.settings-modal` overlay, body replacement, etc.). A leftover
  // non-autoSetup entry keeps `shell.inert` true forever, so every click in
  // the GUI — including the security banner buttons — looks dead.
  for (let i = stack.length - 1; i >= 0; i--) {
    const entry = stack[i];
    if (!entry || !entry.overlay || !entry.overlay.isConnected) stack.splice(i, 1);
  }
  const hasModal = stack.length > 0;
  const blocking = stack.some((m) => !m.autoSetup);
  const top = hasModal ? stack[stack.length - 1] : null;
  const shell = $('shell');
  if (shell) {
    shell.inert = blocking;
    if (blocking) shell.setAttribute('aria-hidden', 'true');
    else shell.removeAttribute('aria-hidden');
  }
  if (document.body) document.body.classList.toggle('modal-open', hasModal);
  stack.forEach((entry, idx) => {
    const isTop = entry === top;
    entry.overlay.inert = !isTop;
    if (isTop) entry.overlay.removeAttribute('aria-hidden');
    else entry.overlay.setAttribute('aria-hidden', 'true');
    entry.overlay.style.zIndex = String(100 + idx * 10);
  });
}

function onModalKeyDown(e) {
  const stack = PDC.modalStack || [];
  if (!stack.length || e.defaultPrevented) return;
  const top = stack[stack.length - 1];
  if (e.key === 'Escape' && !e.ctrlKey && !e.metaKey && !e.altKey) {
    if (top && !top.opts.locked) {
      e.preventDefault();
      e.stopPropagation();
      const wasAutoSetup = !!top.autoSetup;
      top.close();
      if (wasAutoSetup && S && S.howDrawer && S.howDrawer.open) helpClose();
    }
    return;
  }
  if (e.key === 'Tab' && top && top.box) {
    const focusables = modalFocusables(top.box);
    if (!focusables.length) {
      e.preventDefault();
      top.box.focus({ preventScroll: true });
      return;
    }
    const first = focusables[0];
    const last = focusables[focusables.length - 1];
    const active = document.activeElement;
    if (e.shiftKey) {
      if (active === first || active === top.box || !top.box.contains(active)) {
        e.preventDefault();
        last.focus({ preventScroll: true });
      }
    } else if (active === last || !top.box.contains(active)) {
      e.preventDefault();
      first.focus({ preventScroll: true });
    }
  }
}

// Thin app-facing wrappers / shared helpers (kept here to keep app.js slim).
function memoryDialog() { return openMemoryDialog(); }
function skillsDialog() { return openSkillsDialog(); }
function pruneDialog() { return openPruneDialog(); }
function resetDialog() { return openResetDialog(); }

function termFeed(text) {
  RT.termBuf += text;
  if (!RT.term || RT.termQueued) return;
  RT.termQueued = true;
  requestAnimationFrame(() => { RT.termQueued = false; if (RT.term && RT.termBuf) { RT.term.write(RT.termBuf); RT.termBuf = ''; } });
}
function clearTerm() { PDC.api('/api/term_clear', {}); }

export {
  Term,
  _needRoot,
  clearTerm,
  memoryDialog,
  pruneDialog,
  resetDialog,
  skillsDialog,
  termFeed,
  askBtw,
  askSecurityChoice,
  browseDialog,
  btwClear,
  btwClose,
  btwToggle,
  checksDialog,
  consolidateSession,
  deleteCurrentThread,
  openMemoryDialog,
  openPruneDialog,
  openRenameSymbolDialog,
  openResetDialog,
  openSkillsDialog,
  openRecipesDialog,
  openSensorsDialog,
  openImportDialog,
  organizeProfiles,
  renameThread,
  restoreDialog,
  securityPreflight,
  stopGuiServer,
  promptDialog,
  copyText,
  openSetting,
  fireWebNotification,
  toggleWebAlerts,
  calibrateProfile,
  calibrateAllProfiles,
  isNewerVersion,
  setTitleAttention,
  terminalStatusAlert,
  diffMode,
  openPreviewTab,
  collectImageProfiles,
  paintImageGenProfiles,
  createSkillsBrowser,
  rehydrateRemote,
  initRemote,
  modalFocusables,
  syncModalChrome,
  onModalKeyDown,
};
