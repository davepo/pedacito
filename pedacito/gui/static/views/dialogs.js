// pedacito gui view -- Project & helper modals: Browse, Security preflight,
// BTW, Thread rename/delete, Restore, Rename Symbol, Memory, Consolidate,
// Checks, Prune & Reset (extracted from app.js).
import { PDC, S, applyStatus, clear, emit, h, job, refreshState } from '../app.js';
import { swapTranscript } from './workspace.js';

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
  PDC.modal(PDC.t('gui.menu.restore_backup', null, 'Restore a backup'), h('div', {}, h('p', { text: 'Copies the chosen snapshot back over the working tree. Files changed since then are overwritten; files created since stay on disk.' }), sel), [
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
  const body = h('div', {});
  const list = h('div', {});
  const note = h('div', { class: 'muted small-text' });
  const text = h('input', {
    type: 'text', class: 'grow', spellcheck: false,
    placeholder: 'a fact about this repo, e.g. tests run with pytest -q',
  });
  const scope = h('select', {}, [
    h('option', { value: 'project', text: 'this project' }),
    h('option', { value: 'global', text: 'all projects' }),
  ]);
  const add = h('button', {
    class: 'primary', text: 'Remember',
    onclick: () => {
      const t = (text.value || '').trim();
      if (!t) { PDC.toast('Type a fact first.', true); return; }
      PDC.api('/api/memory', { action: 'add', text: t, scope: scope.value }).then((j) => {
        if (!j.ok && !j.stored) PDC.toast(j.detail || 'not stored', true);
        else PDC.toast('Remembered.');
        text.value = '';
        paint(j);
      });
    },
  });
  function facts(rows) {
    const box = h('div', {});
    if (!rows.length) { box.appendChild(h('div', { class: 'tip', text: 'No remembered facts yet.' })); return box; }
    rows.forEach((e) => {
      box.appendChild(h('div', { class: 'row small-text', style: 'padding:2px 0' },
        h('span', { class: 'tag', text: e.scope + '/' + e.category }),
        h('span', { class: 'grow', text: e.text }),
        h('button', {
          class: 'ghost small danger', text: 'Forget',
          onclick: () => {
            PDC.api('/api/memory', { action: 'forget', text: e.text, scope: e.scope })
              .then((j) => { PDC.toast('Forgot ' + (j.forgot || 0) + ' fact(s).'); paint(j); });
          },
        })));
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
    list.appendChild(h('b', { text: 'Remembered facts' }));
    list.appendChild(facts(j.entries || []));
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
  body.appendChild(h('div', { class: 'row', style: 'margin-bottom:10px' }, text, scope, add));
  body.appendChild(note);
  body.appendChild(list);
  PDC.modal('Project memory & repo lessons', body, [{ label: 'Close' }], { wide: true });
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
    h('p', { class: 'small-text', text: 'Deletes this project\u2019s .pedacito/ runtime state (index, sessions, consolidated handoff, backups, events, memory unless kept, generated rules without the authored checkbox) and the auto-plan file (PLAN.md). Source code and .pedacito.toml are never touched. Running background servers are stopped first.' }),
    h('div', { class: 'reset-checks' },
      h('label', { class: 'chk' }, keepMemory, ' Keep remembered facts (memory.md)'),
      h('label', { class: 'chk' }, keepConfig, ' Keep authored rules, skills & prompts'),
      h('label', { class: 'chk' }, reindex, ' Rebuild the static index after reset'),
      h('label', { class: 'chk' }, confirm, ' I understand the index and backups will be removed')),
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
    out.appendChild(h('b', { text: dry ? 'Preview (nothing deleted)' : 'Reset complete' }));
    out.appendChild(h('div', {
      class: 'small-text',
      text: (j.files || 0) + ' file(s), ' + _bytesText(j.bytes) + ' under .pedacito/ ' + (dry ? 'would be cleared.' : 'were cleared.'),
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
      label: 'Preview (Dry Run)',
      onclick: () => {
        PDC.api('/api/project/reset', { ...options(), dry_run: true }).then((j) => show(j, true));
        return false;
      },
    },
    {
      label: PDC.t('settings.reset.confirm_ok', null, 'Reset State'), danger: true,
      onclick: () => {
        if (!confirm.checked) { PDC.toast('Tick the confirmation first.', true); return false; }
        PDC.api('/api/project/reset', options()).then((j) => {
          show(j, false);
          if (j.ok) { PDC.toast(j.summary || 'Project state reset.'); refreshState(); }
        });
        return false;
      },
    }], { wide: true });
}

export {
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
  renameThread,
  restoreDialog,
  securityPreflight,
};
