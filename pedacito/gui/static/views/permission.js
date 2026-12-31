// pedacito gui view -- extracted from app.js; native ES module, no build.
// Shared state and actions live in ../app.js (one store, one PDC surface).
// Live permission broker modal (web, package install, shell, sensitive file,
// external read/write diff review, local service, mode escalation).

import { PDC, S, h, refreshState } from '../app.js';

// ------------------------------------------------ live permission broker ---
// A gated action (web fetch, pip install, unapproved shell/test command,
// sensitive file read) parks its worker thread server-side and surfaces here
// as `status.pending_permission`. The modal is the only way forward: one of
// the four buttons POSTs /api/permission/decide and the server releases the
// waiting thread (Allow Once / Allow for Session / Allow for Project / Always
// Allow / Deny).
const PERM_LABELS = {
  web: 'Web Access', package_install: 'Package Install',
  shell: 'Shell Command', sensitive_file: 'Sensitive File Read',
  test_execution: 'Test Execution',
  external_read: 'External Folder Read',
  external_write: 'External File Write',
  external_move: 'External Move',
  external_delete: 'External Delete',
  local_service: 'Local Service Access',
  mode_escalation: 'Mode Escalation',
  // WP-91002B: outbound secret confirmation (Plan 08 self-hosting fix).
  secret_confirmation: 'Outbound Secrets',
};
const PERM_TIMEOUT_S = 120;
const PERM_DIFF_CLIP = 30;
let permModal = null, permShownId = '';
let permCountdownTimer = null, permKeydown = null;
// Polls can replay the same slot until the worker consumes its decision.
// Never reuse an answer for another request, even one with identical text.
const answered = new Set();
function requestKey(pp) {
  return JSON.stringify([pp.session_id, pp.id, pp.created_at, pp.category]);
}
let permDeadlineMs = 0, permDeadlineId = '';

// --- WP-91001B: remote-grant revision binding ------------------------------
// A pending permission surfaced to a paired device (PDC.remote) is fence-bound
// to (request id, current revision, device grant, nonce). The binding lives in
// memory only -- it is never persisted to storage -- and is sent exactly once
// with the decision. A stale revision answers 409, a replayed/consumed request
// or revoked grant 403; the GUI surfaces the refusal, refreshes state and
// NEVER retries silently or queues offline approvals.
function permissionBindingOf(pp) {
  if (!pp || typeof pp !== 'object') return null;
  const revision = pp.revision != null ? pp.revision : pp.current_revision;
  const grant = pp.device_grant_id != null ? pp.device_grant_id : pp.grant_id;
  if (revision == null && grant == null && pp.nonce == null) return null;
  return { revision: revision, grant_id: grant, nonce: pp.nonce };
}

const pendingBindings = new Map();      // request id -> {revision, grant_id, nonce}
const remoteStatusFetches = new Set();  // in-flight status fetch keys (in-memory)
// Host lock / network-loss safety for paired companions (in-memory only).
let remoteHostLocked = false;
let remoteOnline = (typeof navigator === 'undefined' || navigator.onLine !== false);
function remoteControlBlocked() {
  return !!PDC.remote && (remoteHostLocked || !remoteOnline
    || !!(S && S.connLost));
}
function syncRemoteControlState() {
  if (!permModal || !permModal.box) return;
  const blocked = remoteControlBlocked();
  const box = permModal.box;
  box.querySelectorAll('.modal-foot button').forEach((b) => {
    try {
      b.disabled = blocked;
      if (blocked) b.setAttribute('aria-disabled', 'true');
      else b.removeAttribute('aria-disabled');
    } catch (e) {}
  });
  const note = box.querySelector('#remoteLockNote');
  if (note) {
    note.style.display = blocked ? '' : 'none';
    note.textContent = remoteHostLocked
      ? PDC.t('gui.mobile.locked', null,
          'The host computer is locked \u2014 device management and approvals are disabled until the host is unlocked.')
      : PDC.t('gui.mobile.offline_note', null,
          'You are offline. Mutating controls stay disabled until fresh host state is confirmed.');
  }
}
function rememberPermissionBinding(pp) {
  const id = pp && pp.id != null ? String(pp.id) : '';
  const binding = permissionBindingOf(pp);
  if (!id || !binding) return;
  pendingBindings.set(id, binding);
  if (pendingBindings.size > 64) {
    pendingBindings.delete(pendingBindings.keys().next().value);
  }
}

// Merge the host-safe pre-confirmation + binding fields from
// GET /api/remote/status (confirmation) into a pending_permission payload from
// /api/state. The local state poll carries the request/diff for the modal; the
// remote status carries the revision/grant/nonce binding and the human
// consequences/max-new-spend summary. Never persisted anywhere.
function mergePendingWithRemoteStatus(pp, statusPayload) {
  const base = Object.assign({}, pp || {});
  const src = (statusPayload && typeof statusPayload === 'object')
    ? (statusPayload.confirmation
       || statusPayload.pending_permission || null) : null;
  if (!src || typeof src !== 'object') return base;
  const srcId = src.request_id != null ? src.request_id
    : (src.id != null ? src.id : '');
  if (srcId && base.id != null && String(srcId) !== String(base.id)) return base;
  const keys = ['revision', 'current_revision', 'device_grant_id', 'grant_id',
    'nonce', 'target_file', 'target_path', 'target_session', 'session_id',
    'diff_hunk', 'diff_preview', 'consequences', 'max_new_spend',
    'action_summary', 'detail', 'category', 'request'];
  for (const k of keys) {
    if (src[k] != null && src[k] !== '') base[k] = src[k];
  }
  if (!base.target_path && base.target_file) base.target_path = base.target_file;
  if (!base.diff_preview && base.diff_hunk) base.diff_preview = base.diff_hunk;
  if (!base.action_summary && base.request) base.action_summary = base.request;
  return base;
}

function absorbRemoteStatus(statusPayload) {
  if (!PDC.remote || !S || !S.status) return null;
  if (statusPayload && typeof statusPayload === 'object') {
    remoteHostLocked = !!(statusPayload.locked || statusPayload.host_locked);
    syncRemoteControlState();
  }
  const pp = S.status.pending_permission || null;
  if (!pp || pp.id == null) return null;
  const merged = mergePendingWithRemoteStatus(pp, statusPayload);
  if (merged !== pp) {
    S.status.pending_permission = merged;
    rememberPermissionBinding(merged);
  }
  return merged;
}

function stopPermExtras() {
  if (permCountdownTimer) { clearInterval(permCountdownTimer); permCountdownTimer = null; }
  if (permKeydown) { document.removeEventListener('keydown', permKeydown, true); permKeydown = null; }
}

// Line-numbered diff with an expand/collapse toggle (GUI-05): raise the view
// past the clipped preview without a second request, and number every line.
function renderPermDiff(diffText) {
  const lines = String(diffText || '').replace(/\r\n/g, '\n').split('\n');
  let expanded = false;
  const pre = h('pre', { class: 'perm-diff' });
  const toggle = h('button', {
    class: 'ghost small', style: 'margin-top:4px', text: '',
    onclick: () => { expanded = !expanded; draw(); return false; },
  });
  const wrap = h('div', {}, pre, toggle);

  function lineSpan(line, i) {
    let cls = 'perm-diff-ctx';
    if (line.startsWith('+++') || line.startsWith('---') || line.startsWith('@@')) {
      cls = 'perm-diff-hunk';
    } else if (line.startsWith('+')) {
      cls = 'perm-diff-add';
    } else if (line.startsWith('-')) {
      cls = 'perm-diff-del';
    }
    return h('span', { class: 'perm-diff-line ' + cls },
      h('span', { style: 'display:inline-block;width:3.5em;color:var(--muted);text-align:right;margin-right:0.6em;user-select:none', text: String(i + 1) }),
      line + '\n');
  }

  function draw() {
    pre.replaceChildren();
    const shown = expanded ? lines : lines.slice(0, PERM_DIFF_CLIP);
    shown.forEach((line, i) => pre.appendChild(lineSpan(line, i)));
    const clipped = lines.length > PERM_DIFF_CLIP;
    if (!expanded && clipped) {
      toggle.textContent = PDC.t('gui.perm.diff_expand', { lines: lines.length },
        'Show full diff (' + lines.length + ' lines)');
    } else if (expanded) {
      toggle.textContent = PDC.t('gui.perm.diff_collapse', null, 'Collapse diff');
    } else {
      toggle.textContent = '';
    }
    toggle.style.display = (clipped || expanded) ? '' : 'none';
  }
  draw();
  return wrap;
}

// --- WP-91001B: pre-confirmation summary panel ------------------------------
// Before any confirmation (permission / diff approve) the exact request, the
// target file/session, the diff preview, the consequences and the maximum new
// spend are shown in one labelled panel (#mobilePreconfirm, data-preconfirm
// fields) inside the SAME modal as the decision buttons -- no confirm path
// bypasses it. Fields the pending payload does not carry render as an honest
// em dash instead of being invented.
function preconfirmRow(label, value, field) {
  return h('div', { class: 'preconfirm-row', 'data-preconfirm': field },
    h('span', { class: 'preconfirm-label', text: label + ': ' }),
    (value == null || value === '') ? h('span', { class: 'preconfirm-value muted', text: '\u2014' })
      : h('span', { class: 'preconfirm-value' }, value));
}

function preconfirmBlock(pp) {
  if (!pp || typeof pp !== 'object') return null;
  const rows = [
    preconfirmRow(
      PDC.t('gui.mobile.preconfirm.request', null, 'Exact request'),
      pp.action_summary || pp.request || pp.detail || '', 'request'),
  ];
  const target = pp.target_path || pp.target_file || pp.target || '';
  rows.push(preconfirmRow(
    PDC.t('gui.mobile.preconfirm.target', null, 'Target'), target, 'target'));
  const session = pp.target_session || pp.session_id || '';
  rows.push(preconfirmRow(
    PDC.t('gui.mobile.preconfirm.session', null, 'Session'), session, 'session'));
  const diff = pp.diff_preview || pp.diff_hunk || '';
  rows.push(diff
    ? h('div', { class: 'preconfirm-row', 'data-preconfirm': 'diff' },
        h('span', { class: 'preconfirm-label', text:
          PDC.t('gui.mobile.preconfirm.diff', null, 'Diff preview') + ':' }),
        renderPermDiff(diff))
    : preconfirmRow(
        PDC.t('gui.mobile.preconfirm.diff', null, 'Diff preview'), '', 'diff'));
  rows.push(preconfirmRow(
    PDC.t('gui.mobile.preconfirm.consequences', null, 'Consequences'),
    pp.consequences || '', 'consequences'));
  let spendText = '';
  if (pp.max_new_spend != null && pp.max_new_spend !== '') {
    spendText = (typeof pp.max_new_spend === 'number'
      && isFinite(pp.max_new_spend))
      ? '$' + pp.max_new_spend.toFixed(2) : String(pp.max_new_spend);
  }
  rows.push(preconfirmRow(
    PDC.t('gui.mobile.preconfirm.max_spend', null, 'Max new spend'),
    spendText, 'max_new_spend'));
  return h('div', { id: 'mobilePreconfirm', class: 'preconfirm-panel',
    role: 'group',
    'aria-label': PDC.t('gui.mobile.preconfirm.aria', null,
      'Pre-confirmation summary: review before approving') }, rows);
}

// ------------------------------------------------ external move/delete -----
// WP-9906B: brokered external move/delete use a strictly two-step cautionary
// gate. Step 1 is a blocked-by-default interstitial (safe "Keep Blocked"
// primary; the red "Review..." button only reveals the broker preview).
// Step 2 lists every exact target and offers ONE-SHOT approval only — there
// is deliberately no Allow-Always / Allow-for-Session / Allow-Folder tier and
// NO keyboard shortcut approves: Y/S/P are inert here by design.
const EXT_PREVIEW_CLIP = 12;

function fmtExtBytes(n) {
  const size = Number(n);
  if (!isFinite(size) || size < 0) return '';
  const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB'];
  let v = size;
  for (let i = 0; i < units.length; i++) {
    if (v < 1024 || i === units.length - 1) {
      return (units[i] === 'B' ? String(Math.round(v)) : v.toFixed(1))
        + ' ' + units[i];
    }
    v /= 1024;
  }
  return '';
}

// Normalized target rows: accepts the structured `targets` payload (move:
// {src,dst,size,is_dir}; delete: {path,size,is_dir}) and falls back to the
// flat `canonical_paths` list when `targets` is absent.
function extBrokerTargets(pp) {
  const rows = [];
  const raw = Array.isArray(pp.targets) ? pp.targets : [];
  raw.forEach((t) => {
    if (typeof t === 'string') {
      if (t.trim()) rows.push({ src: t.trim(), dst: '', isDir: false });
      return;
    }
    if (!t || typeof t !== 'object') return;
    let src = String(t.src || t.path || t.from || '');
    let dst = String(t.dst || t.to || '');
    if (!src && dst) { src = dst; dst = ''; }
    if (src) rows.push({ src: src, dst: dst, isDir: !!t.is_dir });
  });
  if (!rows.length && Array.isArray(pp.canonical_paths)) {
    pp.canonical_paths.forEach((p) => {
      const text = String(p || '').trim();
      if (text) rows.push({ src: text, dst: '', isDir: false });
    });
  }
  return rows;
}

// Hard-denylisted / protected targets get ZERO override: the backend refuses
// them before prompting, and it flags the refusal in the payload. `one-shot`
// approvals also set `always_allow_blocked`, so a bare flag alone is NOT a
// hard denial — only an explicit marker (or `override_allowed: false`) is.
// The GUI has no filesystem access, so the host denylist itself is enforced
// server-side; this only honours the backend's marker fields defensively.
function extBrokerHardDenied(pp) {
  if (pp.hard_denied === true || pp.zero_override === true
    || pp.protected_host === true || pp.denylist_hit === true
    || pp.denylisted === true) return true;
  if (Array.isArray(pp.denylist_hits) && pp.denylist_hits.length) return true;
  if (pp.always_allow_blocked && pp.override_allowed === false) return true;
  return false;
}

let extStep = 1;

function decidePermission(id, decision) {
  const key = permShownId;
  if (!key || answered.has(key)) return;
  if (remoteControlBlocked()) {
    // Never queue or send an offline/locked-host approval; keep the modal
    // open until a fresh host state is confirmed.
    PDC.toast(PDC.t('gui.perm.refused_403', null,
      'This decision is not permitted for this device grant.'), true);
    return;
  }
  answered.add(key);
  if (answered.size > 64) answered.delete(answered.values().next().value);
  stopPermExtras();
  if (permModal) { const m = permModal; permModal = null; permShownId = ''; m.close(); }
  // A remote/PWA session approves/denies through the remote permission endpoint
  // (read-only mode still permits it); the local GUI uses the loopback route.
  const path = PDC.remote ? '/api/remote/permission' : '/api/permission/decide';
  // WP-91001B: a paired-device decision carries the full binding (request id,
  // current revision, device grant, nonce) exactly once. When the pending
  // payload predates the binding fields the request degrades gracefully to
  // the plain body -- the backend then enforces its own policy.
  const body = { id: id, decision: decision };
  if (PDC.remote) {
    const binding = pendingBindings.get(String(id));
    if (binding) {
      if (binding.revision != null) {
        body.revision = binding.revision;
        body.current_revision = binding.revision;
      }
      if (binding.grant_id != null) {
        body.device_grant_id = binding.grant_id;
        body.grant_id = binding.grant_id;
      }
      if (binding.nonce != null) body.nonce = binding.nonce;
    }
  }
  PDC.api(path, body).then((j) => {
    // GUI-05: surface the backend refusal / 409 detail instead of discarding
    // the JSON response (Always-Allow refusal, session mismatch, stale slot).
    if (!j || !j.ok) {
      answered.delete(key);
      if (j && j._status === 409) {
        // Stale revision / already-consumed request: show it, refresh, and
        // never retry silently -- a fresh state must be confirmed first.
        PDC.toast(j?.detail || PDC.t('gui.perm.stale_revision', null,
          'Decision refused: the host state changed. A fresh confirmation will be requested.'), true);
      } else if (j && j._status === 403) {
        PDC.toast(j?.detail || PDC.t('gui.perm.refused_403', null,
          'This decision is not permitted for this device grant.'), true);
      } else {
        PDC.toast(j?.detail || 'This permission request could not be decided.', true);
      }
    } else if (j && j.detail) {
      PDC.toast(j.detail, true);
    }
    pendingBindings.delete(String(id));
    refreshState();
  }, () => { answered.delete(key); pendingBindings.delete(String(id)); refreshState(); });
}

function syncPermissionModal(s) {
  const pp = s.pending_permission || null;
  if (pp && pp.id) {
    // A paired companion needs the host revision/grant/nonce binding before it
    // may show (or answer) the confirmation. Fetch the read-only remote status
    // once, merge the pre-confirmation payload, then show the modal; never
    // answer from stale local-only fields.
    const fetchKey = String(pp.session_id || '') + '|' + String(pp.id) + '|'
      + String(pp.created_at || '');
    if (PDC.remote && !permissionBindingOf(pp)
        && !remoteStatusFetches.has(fetchKey)) {
      remoteStatusFetches.add(fetchKey);
      PDC.api('/api/remote/status').then((j) => {
        remoteStatusFetches.delete(fetchKey);
        let merged = pp;
        if (j && j.ok !== false
            && !(j._status && Number(j._status) >= 400)) {
          merged = mergePendingWithRemoteStatus(pp, j);
          if (S && S.status && S.status.pending_permission
              && String(S.status.pending_permission.id) === String(pp.id)) {
            S.status.pending_permission = merged;
          }
          remoteHostLocked = !!(j.locked || j.host_locked);
          rememberPermissionBinding(merged);
          syncRemoteControlState();
        }
        if (PDC.remote && merged === pp) {
          // A response marker or mismatch must not block a fresh fetch next
          // poll; never remember an unbound decision.
          remoteStatusFetches.delete(fetchKey);
        }
        if (S && S.status && S.status.pending_permission
            && String(S.status.pending_permission.id) === String(pp.id)) {
          showPermissionModal(merged, S.status);
        }
      }, () => {
        remoteStatusFetches.delete(fetchKey);
        if (S && S.status && S.status.pending_permission
            && String(S.status.pending_permission.id) === String(pp.id)) {
          showPermissionModal(pp, S.status);
        }
      });
      return;
    }
    if (PDC.remote) rememberPermissionBinding(pp);
    showPermissionModal(pp, s);
  } else if (!pp && permShownId) {            // answered/timed out: close it
    permShownId = '';
    stopPermExtras();
    if (permModal) { const m = permModal; permModal = null; m.close(); }
  }
}

// The four-tier buttons shared by the standard categories: Allow Once, Allow
// for Session, Allow for Project (when a scoped pattern/root applies), and
// Always Allow (with a global-config warning badge for shell/package install).
// Security approval verbs stay strictly literal (never persona-relabelled).
function standardButtons(pp, btn) {
  const buttons = [
    btn(PDC.t('gui.perm.allow_once', null, 'Allow Once'), 'allow_once',
      { primary: true, noPicard: true, noPersona: true, title: 'Shortcut: Y' }),
    btn(PDC.t('gui.perm.allow_session', null, 'Allow for Session'), 'allow_session',
      { noPicard: true, noPersona: true, title: 'Shortcut: S' }),
  ];
  // WP-91001B / Plan 04: shell & test-execution requests get an explicit
  // sandboxed-workspace-shell session grant. It never appears for blocked,
  // external, package_install, local_service or mode categories (those keep
  // their own, narrower tiers), and the PolicyEngine hard denylist is
  // enforced server-side regardless of this choice.
  const cat0 = String(pp.category || '');
  if (cat0 === 'shell' || cat0 === 'test_execution') {
    buttons.push(btn(PDC.t('gui.perm.allow_sandbox_shell', null,
      'Allow sandboxed workspace shell for session'), 'allow_sandbox_shell',
      { noPicard: true, noPersona: true }));
  }
  if (pp.suggested_pattern && pp.project_root) {
    buttons.push(btn(PDC.t('gui.perm.allow_project', { pattern: pp.suggested_pattern },
      "Allow '" + pp.suggested_pattern + "' in this project"), 'allow_project',
      { noPicard: true, noPersona: true, title: 'Shortcut: P' }));
  }
  buttons.push(btn(PDC.t('gui.perm.allow_always', null, 'Always Allow'),
    'allow_always', { noPicard: true, noPersona: true }));
  buttons.push(btn(PDC.t('gui.perm.deny', null, 'Deny & Redirect'), 'deny',
    { danger: true, noPicard: true, noPersona: true, title: 'Shortcut: N or Esc' }));
  return buttons;
}

// Step renderer for the external move/delete two-step gate. `step` is the
// module-level `extStep` (1 = interstitial, 2 = broker preview); advancing
// re-opens the modal in place against the SAME pending request without
// sending any server decision.
function showExtBrokerModal(pp, s, key) {
  const cat = pp.category || '';
  const isMove = cat === 'external_move';
  const opVerb = isMove ? 'move' : 'delete';
  const opLabel = PDC.t(isMove ? 'gui.perm.external_move' : 'gui.perm.external_delete',
    null, PERM_LABELS[cat] || cat);
  const rows = extBrokerTargets(pp);
  const hardDenied = extBrokerHardDenied(pp);
  const itemCount = (Number.isInteger(pp.item_count) && pp.item_count >= 0)
    ? pp.item_count : rows.length;
  const sizeText = fmtExtBytes(pp.total_size);
  const permanent = pp.permanent_delete === true;
  const warning = String(pp.warning || '');
  const undoOk = pp.undo_available === true;
  let resolved = false;

  const pathLine = (r) => (isMove && r.dst)
    ? (r.src + ' \u2192 ' + r.dst) : r.src;

  const statLine = () => {
    const parts = [PDC.t('gui.perm.ext.items', { count: itemCount },
      itemCount + ' item(s)')];
    if (sizeText) {
      parts.push(PDC.t('gui.perm.ext.total_size', { size: sizeText },
        'total size ' + sizeText));
    }
    return parts.join(' \u00B7 ');
  };

  const targetList = (clip) => {
    const list = h('div', { class: 'perm-target perm-ext-targets' });
    const shown = clip > 0 ? rows.slice(0, clip) : rows;
    shown.forEach((r) => list.appendChild(
      h('div', { class: 'perm-ext-path' }, h('code', { text: pathLine(r) }))));
    if (clip > 0 && rows.length > clip) {
      list.appendChild(h('div', { class: 'perm-ext-more muted small-text',
        text: PDC.t('gui.perm.ext.more', { count: rows.length - clip },
          '\u2026 (+' + (rows.length - clip) + ' more)') }));
    }
    if (!shown.length) {
      list.appendChild(h('div', { class: 'perm-ext-path' },
        h('code', { text: pp.target_path || pp.detail || '(no target shown)' })));
    }
    return list;
  };

  const step1Children = () => [
    h('div', { class: 'perm-badge pb-' + cat, text: opLabel }),
    h('p', { class: 'perm-sum',
      text: pp.action_summary || 'The model requests this action.' }),
    pp.reason ? h('p', { class: 'perm-why' }, h('b', { text: 'Why: ' }), pp.reason) : null,
    h('p', { class: 'perm-risk perm-ext-risk',
      text: PDC.t('gui.perm.ext.blocked_note', null,
        'This action is blocked by default: it would ' + opVerb
        + ' files outside the project. Nothing has happened yet.') }),
    h('p', { class: 'perm-why',
      text: PDC.t('gui.perm.ext.scope_line', null,
        'Exact canonical paths \u2014 ') + statLine() }),
    targetList(EXT_PREVIEW_CLIP),
  ];

  const step2Children = () => {
    const kids = [
      h('div', { class: 'perm-badge pb-' + cat, text: opLabel }),
      h('p', { class: 'perm-sum',
        text: pp.action_summary || 'The model requests this action.' }),
      h('p', { class: 'perm-why', text: PDC.t('gui.perm.ext.preview_head', null,
        'Broker preview \u2014 every affected path:') }),
      h('p', { class: 'perm-why', text: statLine() }),
      targetList(0),
    ];
    if (warning) {
      kids.push(h('p', { class: 'perm-risk perm-ext-warning', text: warning }));
    } else if (permanent) {
      kids.push(h('p', { class: 'perm-risk perm-ext-warning', text:
        PDC.t('gui.perm.ext.permanent', null,
          'Permanent delete \u2014 cannot be undone with /undo') }));
    }
    if (undoOk && !permanent) {
      kids.push(h('p', { class: 'perm-why', text:
        PDC.t('gui.perm.ext.undo_note', null,
          '/undo can reverse this after it runs.') }));
    }
    if (hardDenied) {
      const why = pp.always_allow_block_reason || 'protected host path';
      kids.push(h('p', { class: 'perm-blocked-note', text:
        PDC.t('gui.perm.ext.refusal', { why: why },
          'Protected host path (' + why
          + '): refusal is final \u2014 no override is available.') }));
    } else {
      kids.push(h('p', { class: 'perm-risk', text: PDC.t(
        isMove ? 'gui.perm.ext.move_risk' : 'gui.perm.ext.delete_risk', null,
        isMove
          ? 'One-time approval only: this exact move runs once and is recorded so /undo can reverse it.'
          : 'Strictly one-shot: this approves this exact delete once. No Always Allow or session grant exists for external deletes.') }));
    }
    return kids;
  };

  const choose = (decision) => {
    if (resolved || permShownId !== key) return;
    if (decision !== 'deny' && decision !== 'allow_once') return;
    resolved = true;
    stopPermExtras();
    PDC.decidePermission(pp.id, decision);
  };
  const btn = (label, decision, extra) => Object.assign(
    { label: label, stay: true, noPicard: true, noPersona: true,
      onclick: () => { if (decision) choose(decision); return false; } },
    extra || {});

  const keepBlockedBtn = () => btn(
    PDC.t('gui.perm.ext.keep_blocked', null, 'Keep Blocked'), 'deny',
    { primary: true, title: 'Shortcut: Enter or Esc' });

  const buttonsFor = () => {
    if (extStep !== 2) {
      return [
        keepBlockedBtn(),
        btn(PDC.t(isMove ? 'gui.perm.ext.review_move' : 'gui.perm.ext.review_delete',
          null, isMove ? 'Review External Move\u2026' : 'Review External Delete\u2026'),
          null, { danger: true, onclick: () => { advance(); return false; } }),
      ];
    }
    if (hardDenied) return [keepBlockedBtn()];   // zero override
    return [
      keepBlockedBtn(),
      btn(PDC.t(isMove ? 'gui.perm.ext.approve_move' : 'gui.perm.ext.approve_delete',
        null, isMove ? 'Approve One-Time Move' : 'Approve One-Shot Delete'),
        'allow_once', { danger: true }),
    ];
  };

  const titleFor = () => {
    if (extStep !== 2) return PDC.t('gui.perm.ext.step1_title', null,
      'Blocked by default \u2014 external ' + opVerb);
    return hardDenied
      ? PDC.t('gui.perm.ext.refusal_title', null, 'External ' + opVerb + ' refused')
      : PDC.t('gui.perm.ext.step2_title', null, 'Review external ' + opVerb);
  };

  const buildBody = () => {
    const children = extStep === 2 ? step2Children() : step1Children();
    const totalPending = Math.max(1, Number(s.pending_permission_count) || 1);
    const shortcutHint = extStep === 2
      ? PDC.t('gui.perm.ext.hint_step2', null, 'Enter / Esc / N = Keep Blocked')
      : PDC.t('gui.perm.ext.hint_step1', null,
          'Enter / Esc = Keep Blocked \u00B7 R = Review');
    const queueLine = h('div',
      { style: 'display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-top:8px;font-size:11.5px' },
      h('span', { style: 'color:var(--muted)', class: 'perm-countdown', text: '' }),
      totalPending > 1 ? h('span', { style: 'color:var(--muted)', text: ' \u00B7 '
        + PDC.t('gui.perm.queue_count', { current: 1, total: totalPending },
            '1 of ' + totalPending + ' pending') }) : null,
      h('span', { style: 'color:var(--muted);margin-left:auto', text: shortcutHint }));
    return h('div', { class: 'perm' }, children, queueLine);
  };

  const advance = () => {
    if (resolved || extStep !== 1) return;
    extStep = 2;
    const m = permModal;
    permModal = null;
    if (m) m.close();                 // clears identity via onClose
    permShownId = key;                // same pending request, still unanswered
    openStep();
  };

  function openStep() {
    stopPermExtras();
    if (permModal) { const prev = permModal; permModal = null; prev.close(); }
    permShownId = key;
    const body = buildBody();
    permModal = PDC.modal(titleFor(), body, buttonsFor(),
      { narrow: true, locked: true,
        onClose: () => { permModal = null; permShownId = ''; stopPermExtras(); } });
    // The safe default always gets initial focus: Enter (native button
    // activation) keeps the action blocked. Deliberately NO Y/S/P shortcut
    // exists for these categories — one-shot approval is click-only.
    const primaryBtn = permModal && permModal.box
      && permModal.box.querySelector('.modal-foot button.primary');
    if (primaryBtn && primaryBtn.focus) primaryBtn.focus();
    // Mark the red cautionary actions (Review… / Approve One-Shot…) so they
    // render visually distinct from both the safe primary and a plain deny.
    if (permModal && permModal.box) {
      permModal.box.querySelectorAll('.modal-foot button.danger')
        .forEach((b) => b.classList.add('perm-caution'));
    }

    permKeydown = (e) => {
      if (resolved || !permModal || !permModal.box || !permModal.box.isConnected) return;
      if (e.defaultPrevented || e.metaKey || e.ctrlKey || e.altKey) return;
      if (e.repeat || e.isComposing || e.keyCode === 229) return;
      const target = e.target;
      const t = (target && target.tagName) || '';
      if (t === 'INPUT' || t === 'TEXTAREA' || t === 'SELECT'
        || (target && target.isContentEditable)) return;
      const k = (e.key || '').toLowerCase();
      if (k === 'n' || k === 'escape') { e.preventDefault(); e.stopPropagation(); choose('deny'); }
      else if (k === 'r' && extStep === 1) { e.preventDefault(); e.stopPropagation(); advance(); }
      // Y / S / P are intentionally inert for external move/delete.
    };
    document.addEventListener('keydown', permKeydown, true);

    // 120s countdown, shared deadline with the standard modal (W012).
    if (permDeadlineId !== key || !permDeadlineMs) {
      permDeadlineId = key;
      permDeadlineMs = pp.expires_at ? Number(pp.expires_at) * 1000
        : Date.now() + PERM_TIMEOUT_S * 1000;
    }
    let remaining = Math.max(0, Math.ceil((permDeadlineMs - Date.now()) / 1000));
    const writeCountdown = () => {
      const el = permModal && permModal.box
        && permModal.box.querySelector('.perm-countdown');
      if (el) {
        el.textContent = PDC.t('gui.perm.countdown', { seconds: remaining },
          'Time left: ' + remaining + 's');
      }
    };
    writeCountdown();
    permCountdownTimer = setInterval(() => {
      remaining = Math.max(0, remaining - 1);
      writeCountdown();
      if (remaining <= 0 && permModal) {
        const m = permModal; permModal = null; permShownId = '';
        stopPermExtras(); m.close();
      }
    }, 1000);
  }

  openStep();
}

function showPermissionModal(pp, s) {
  const key = requestKey(pp);
  if (answered.has(key) || permShownId === key) return;
  rememberPermissionBinding(pp);
  stopPermExtras();
  if (permModal) { const prev = permModal; permModal = null; prev.close(); }
  permShownId = key;
  const cat = pp.category || '';
  // WP-9906B: brokered external move/delete use their own two-step gate
  // (blocked-by-default interstitial -> one-shot broker preview). A replayed
  // request (poll replay after timeout/close) always restarts at step 1.
  if (cat === 'external_move' || cat === 'external_delete') {
    extStep = 1;
    showExtBrokerModal(pp, s, key);
    return;
  }
  // WP-91001B: a paired device grant may only answer allow_once or deny --
  // blanket approvals are refused server-side with 403, so the modal never
  // offers them from a remote/PWA session in the first place.
  const remoteGrant = !!PDC.remote;
  const isExtWrite = cat === 'external_write';
  const blocked = isExtWrite && pp.always_allow_blocked;
  const isMode = cat === 'mode_escalation';
  const isLocalSvc = cat === 'local_service';
  // WP-91002B: outbound secret confirmation gets its own narrow gate --
  // Redact & send / Acknowledge & send as-is / session-scoped Auto-redact /
  // Cancel. Never the generic Allow tiers, and never a blanket allow (the
  // backend refuses to persist one for this category).
  const isSecretConfirm = !!pp.secret_confirmation
    || cat === 'secret_confirmation';
  const special = cat === 'external_read' ? 'external_read'
    : cat === 'mode_escalation' ? 'mode_escalation'
    : isExtWrite ? 'external_write'
    : isLocalSvc ? 'local_service' : null;
  const label = special
    ? PDC.t('gui.perm.' + special, null, PERM_LABELS[special])
    : isSecretConfirm
      ? PERM_LABELS.secret_confirmation
      : (PERM_LABELS[cat] || cat);

  const children = [
    h('div', { class: 'perm-badge pb-' + cat, text: label }),
    h('p', { class: 'perm-sum', text: pp.action_summary || 'The model requests this action.' }),
    pp.reason ? h('p', { class: 'perm-why' }, h('b', { text: 'Why: ' }), pp.reason) : null,
  ];
  // WP-91001B: the consolidated pre-confirmation summary rides in the same
  // modal as the decision buttons (fields fall back to an em dash when the
  // pending payload omits them).
  const preconfirm = preconfirmBlock(pp);
  if (preconfirm) children.push(preconfirm);
  if (remoteGrant) {
    const lockNote = h('p', { id: 'remoteLockNote', class: 'perm-risk',
      'aria-live': 'polite' });
    lockNote.style.display = remoteControlBlocked() ? '' : 'none';
    children.push(lockNote);
  }

  if (isExtWrite) {
    children.push(
      h('div', { class: 'perm-target' },
        h('b', { text: PDC.t('gui.perm.target', null, 'Target') + ': ' }),
        h('code', { text: pp.target_path || pp.detail || '(no target shown)' })
      )
    );
    if (pp.diff_preview) {
      children.push(renderPermDiff(pp.diff_preview));
    } else if (pp.detail) {
      children.push(h('pre', { class: 'perm-detail', text: pp.detail }));
    }
    if (blocked) {
      const whyBlocked = pp.always_allow_block_reason || 'protected host path';
      children.push(h('p', {
        class: 'perm-blocked-note',
        text: 'Protected host paths cannot be approved, even once (' + whyBlocked + ').',
      }));
    } else children.push(h('p', {
      class: 'perm-risk',
      text: 'This approves an actual file write outside the project. Protected host paths are always refused.',
    }));
  } else if (isMode) {
    children.push(h('pre', { class: 'perm-detail', text: pp.detail || pp.setting_key || '' }));
    children.push(h('p', { class: 'perm-risk', text: pp.setting_key
      ? 'Enable ' + pp.setting_key + ' for this action. It may run immediately. External writes still require separate authorization.'
      : 'Switch from read-only mode to editing. This does not approve a specific file write or bypass review.' }));
  } else if (isLocalSvc) {
    const ports = Array.isArray(pp.service_ports) ? pp.service_ports : [];
    const portsText = ports.map((p) => 'localhost:' + p).join(', ');
    if (pp.service_cli || portsText) {
      const targetParts = [];
      if (pp.service_cli) {
        targetParts.push(
          h('span', {},
            h('b', { text: PDC.t('gui.perm.service_cli', null, 'Service CLI') + ': ' }),
            h('code', { text: pp.service_cli })
          )
        );
      }
      if (portsText) {
        if (targetParts.length) targetParts.push(document.createTextNode('  \u00B7  '));
        targetParts.push(
          h('span', {},
            h('b', { text: PDC.t('gui.perm.service_ports', null, 'Loopback port(s)') + ': ' }),
            h('code', { text: portsText })
          )
        );
      }
      children.push(h('div', { class: 'perm-target' }, targetParts));
    }
    children.push(h('pre', { class: 'perm-detail', text: pp.detail || '(no command shown)' }));
    const svcHint = portsText
      ? PDC.t('gui.perm.local_service_hint', { ports: portsText },
          'Only the approved loopback port(s) (' + portsText + ') are bridged inside the OS sandbox for this command.')
      : PDC.t('gui.perm.local_service_hint_cli', null,
          'Scoped to this local service CLI inside the OS sandbox; no broad network access is granted.');
    children.push(h('p', { class: 'perm-risk', text: svcHint }));
  } else if (isSecretConfirm) {
    // WP-91002B: masked findings only -- the broker payload never carries raw
    // secret values (the backend sets raw_secret_values=false).
    children.push(h('p', { class: 'perm-risk', text:
      PDC.t('gui.perm.secret.desc', null,
        'Secrets were detected in the outbound prompt. The findings below are '
        + 'masked \u2014 raw values are never shown.') }));
    children.push(h('pre', { class: 'perm-detail',
      text: pp.detail || '(no findings shown)' }));
    children.push(h('p', { class: 'perm-risk small-text', text:
      PDC.t('gui.perm.secret.auto_redact_hint', null,
        'Auto-redact applies only to this session/run and is never persisted '
        + 'as a global allow; it only ever redacts \u2014 raw secrets leave '
        + 'only with an explicit acknowledgement.') }));
    if (remoteGrant) {
      children.push(h('p', { class: 'perm-blocked-note', text:
        'A paired device cannot approve sending outbound secrets. Cancel here, '
        + 'or decide on the host machine \u2014 this request fails closed '
        + 'otherwise.' }));
    }
  } else {
    children.push(h('pre', { class: 'perm-detail', text: pp.detail || '(no target shown)' }));
    children.push(special
      ? h('p', { class: 'perm-risk', text: PDC.t('gui.perm.' + special + '_hint', null, '') })
      : h('p', { class: 'perm-risk', text: 'Risk: ' + (pp.risk_level || 'medium') +
        ' \u00B7 the run is paused until you decide. Deny & Redirect tells the ' +
        'model to proceed with local project files only.' }));
  }

  // WP-91001B / Plan 04: "Allow for Session" on a shell or test command
  // grants the safe command family (e.g. pytest, git, ruff) for the session,
  // not the verbatim arguments. Say so explicitly next to the buttons.
  if (!remoteGrant && (cat === 'shell' || cat === 'test_execution')) {
    children.push(h('p', { class: 'perm-risk small-text', text:
      PDC.t('gui.perm.allow_family_session', null,
        'Allow for Session approves this safe command family for the rest of the session.') }));
  }

  // Explicit global-config warning copy for shell/package install (GUI-05):
  // "Always Allow" flips a user-level config knob that applies to ALL projects.
  if (cat === 'shell' || cat === 'package_install') {
    children.push(h('p', { style: 'margin:0;color:var(--warning);font-size:11.5px', text:
      PDC.t('gui.perm.always_warning', null,
        'This changes a global setting that applies to every project.') }));
  }

  let resolved = false;
  const choose = (decision) => {
    if (resolved || permShownId !== key || (blocked && decision !== 'deny')) return;
    if (remoteControlBlocked()) return;
    resolved = true;
    stopPermExtras();
    PDC.decidePermission(pp.id, decision);
  };

  // Live countdown + queue count ("1 of N pending") + shortcut legend.
  const totalPending = Math.max(1, Number(s.pending_permission_count) || 1);
  const canProjectAllow = !isExtWrite && !isLocalSvc && !isMode && !!(pp.suggested_pattern && pp.project_root);
  const shortcutHint = isSecretConfirm ? 'Shortcuts: Esc = Cancel'
    : remoteGrant ? 'Shortcuts: Y = Allow Once \u00B7 N / Esc = Deny'
    : blocked ? 'N / Esc = Deny' : canProjectAllow
    ? 'Shortcuts: Y = Allow Once \u00B7 S = Session \u00B7 P = Project \u00B7 N / Esc = Deny'
    : 'Shortcuts: Y = Allow Once \u00B7 S = Session \u00B7 N / Esc = Deny';
  const queueLine = h('div', { style: 'display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-top:8px;font-size:11.5px' },
    h('span', { style: 'color:var(--muted)', class: 'perm-countdown', text: '' }),
    totalPending > 1 ? h('span', { style: 'color:var(--muted)', text: ' \u00B7 '
      + PDC.t('gui.perm.queue_count', { current: 1, total: totalPending },
          '1 of ' + totalPending + ' pending') }) : null,
    h('span', { style: 'color:var(--muted);margin-left:auto', text: shortcutHint }));

  const body = h('div', { class: 'perm' }, children, queueLine);
  const btn = (label, decision, extra) => Object.assign(
    { label: label, stay: true, noPicard: true, noPersona: true,
      onclick: () => { choose(decision); return false; } },
    extra || {});

  let buttons;
  if (isSecretConfirm) {
    // WP-91002B: outbound secret confirmation. Local decisions map to the
    // canonical backend actions (redact / acknowledge / auto_redact / cancel);
    // a paired device grant can never approve a raw send (the companion
    // server only accepts allow_once/deny, and allow_once would map to an
    // unacknowledged raw send), so remote/PWA fails closed to Cancel only.
    if (remoteGrant) {
      buttons = [
        btn(PDC.t('gui.perm.secret.cancel', null, 'Cancel'), 'deny',
          { danger: true, title: 'Shortcut: Esc' }),
      ];
    } else {
      const secretNotices = {
        redact: ['gui.perm.secret.redacted_notice',
                 'Outbound secrets redacted before sending.'],
        acknowledge: ['gui.perm.secret.ack_notice',
                      'Outbound secrets acknowledged for this request.'],
        auto_redact: ['gui.perm.secret.auto_redact_notice',
                      'Auto-redacting outbound secrets for this session/run.'],
        cancel: ['gui.perm.secret.cancelled_notice',
                 'Cancelled \u2014 nothing was sent.'],
      };
      const secretBtn = (decision, labelKey, fallback, extra) => {
        const b = btn(PDC.t(labelKey, null, fallback), decision, extra);
        const inner = b.onclick;
        b.onclick = () => {
          try {
            const pair = secretNotices[decision];
            if (pair && typeof PDC.toast === 'function') {
              PDC.toast(PDC.t(pair[0], null, pair[1]));
            }
          } catch (e) {}
          return inner ? inner() : undefined;
        };
        return b;
      };
      buttons = [
        secretBtn('redact', 'gui.perm.secret.redact', 'Redact & send',
          { primary: true }),
        secretBtn('acknowledge', 'gui.perm.secret.acknowledge',
          'Acknowledge & send as-is'),
        secretBtn('auto_redact', 'gui.perm.secret.auto_redact',
          'Auto-redact outbound secrets & continue'),
        secretBtn('cancel', 'gui.perm.secret.cancel', 'Cancel',
          { danger: true, title: 'Shortcut: Esc' }),
      ];
    }
  } else if (remoteGrant) {
    // WP-91001B: device grants answer allow_once or deny -- nothing else.
    buttons = [
      btn(PDC.t('gui.perm.allow_once', null, 'Allow Once'), 'allow_once',
        { primary: true, noPicard: true, noPersona: true, title: 'Shortcut: Y' }),
      btn(PDC.t('gui.perm.deny', null, 'Deny & Redirect'), 'deny',
        { danger: true, noPicard: true, noPersona: true, title: 'Shortcut: N or Esc' }),
    ];
  } else if (blocked) {
    buttons = [btn(PDC.t('gui.perm.deny', null, 'Deny & Redirect'), 'deny', { danger: true, title: 'Shortcut: N or Esc' })];
  } else if (isMode) {
    const action = pp.setting_key ? 'Enable capability' : 'Switch mode';
    buttons = [
      btn(action + ' once', 'allow_once', { primary: true, title: 'Shortcut: Y' }),
      // WP-91001B: a session-scoped mode grant enables in-workspace writes
      // for the whole session (backend enforces the scope).
      btn(pp.setting_key ? action + ' for session'
        : PDC.t('gui.perm.allow_workspace_session', null,
          'Allow writes in this workspace for session'),
        'allow_session', { title: 'Shortcut: S' }),
      btn(PDC.t('gui.perm.deny', null, 'Deny & Redirect'), 'deny', { danger: true, title: 'Shortcut: N or Esc' }),
    ];
  } else if (isExtWrite) {
    const fileOnly = pp.key && pp.key === pp.target_path;
    buttons = [
      btn(PDC.t('gui.perm.external_write.allow_once', null, 'Allow This Edit'),
        'allow_once', { primary: true, title: 'Shortcut: Y' }),
      btn(fileOnly ? 'Allow File for Session' :
        PDC.t('gui.perm.external_write.allow_session', null, 'Allow Folder for Session'),
        'allow_session', { title: 'Shortcut: S' }),
      btn(fileOnly ? 'Always Allow File' :
        PDC.t('gui.perm.external_write.allow_always', null, 'Always Allow Folder'),
        'allow_always'),
      btn(PDC.t('gui.perm.deny', null, 'Deny & Redirect'),
        'deny', { danger: true, title: 'Shortcut: N or Esc' }),
    ];
  } else if (isLocalSvc) {
    buttons = [
      btn(PDC.t('gui.perm.local_service.allow_once', null, 'Allow Once'),
        'allow_once', { primary: true, title: 'Shortcut: Y' }),
      btn(PDC.t('gui.perm.local_service.allow_session', null, 'Allow for Session'),
        'allow_session', { title: 'Shortcut: S' }),
      btn(PDC.t('gui.perm.deny', null, 'Deny & Redirect'),
        'deny', { danger: true, title: 'Shortcut: N or Esc' }),
    ];
  } else {
    buttons = standardButtons(pp, btn);
  }

  // Keyboard shortcuts (capture phase so background inputs never swallow Y/S/P/N/Esc
  // and matched keys never fall through to a deny/close handler):
  // Y = Allow Once, S = Session, P = Project (when shown), N/Esc = Deny.
  // W006: ignore held key-repeat and active IME composition, and scope strictly
  // to the active, connected permission dialog.
  permKeydown = (e) => {
    if (resolved || !permModal || !permModal.box || !permModal.box.isConnected) return;
    if (e.defaultPrevented || e.metaKey || e.ctrlKey || e.altKey) return;
    if (e.repeat || e.isComposing || e.keyCode === 229) return;
    const target = e.target;
    const t = (target && target.tagName) || '';
    if (t === 'INPUT' || t === 'TEXTAREA' || t === 'SELECT' || (target && target.isContentEditable)) return;
    const k = (e.key || '').toLowerCase();
    // WP-91002B: secret confirmation never auto-approves -- Y/S/P are inert
    // here by design and only Esc/N cancel (fail closed).
    if (isSecretConfirm) {
      if (k === 'escape' || k === 'n') {
        e.preventDefault(); e.stopPropagation();
        choose(remoteGrant ? 'deny' : 'cancel');
      } else if (k === 'y' || k === 's' || k === 'p') {
        e.preventDefault(); e.stopPropagation();
      }
      return;
    }
    // On a device grant only Y (allow once) and N/Esc (deny) exist: the
    // session/project buttons are never rendered, so their shortcuts are
    // inert too.
    if (k === 'y' && !blocked) { e.preventDefault(); e.stopPropagation(); choose('allow_once'); }
    else if (k === 's' && !blocked && !remoteGrant) { e.preventDefault(); e.stopPropagation(); choose('allow_session'); }
    else if (k === 'p' && canProjectAllow && !remoteGrant) { e.preventDefault(); e.stopPropagation(); choose('allow_project'); }
    else if (k === 'n' || k === 'escape') { e.preventDefault(); e.stopPropagation(); choose('deny'); }
  };
  document.addEventListener('keydown', permKeydown, true);

  const title = blocked ? 'Write blocked'
    : isSecretConfirm
      ? PDC.t('gui.perm.secret.title', null, 'Outbound secrets detected')
    : isExtWrite ? 'Approve file write?'
    : isMode ? (pp.setting_key ? 'Enable capability?' : 'Switch mode?') : 'Permission requested';
  permModal = PDC.modal(title, body, buttons,
    { narrow: !(isExtWrite && pp.diff_preview), locked: true,
      onClose: () => { permModal = null; permShownId = ''; stopPermExtras(); } });
  syncRemoteControlState();
  const primaryBtn = permModal && permModal.box && permModal.box.querySelector('.modal-foot button.primary');
  if (primaryBtn && primaryBtn.focus) primaryBtn.focus();

  // Live 120s countdown inside the modal; preserve deadline across language switches (W012).
  if (permDeadlineId !== key || !permDeadlineMs) {
    permDeadlineId = key;
    permDeadlineMs = pp.expires_at ? Number(pp.expires_at) * 1000 : Date.now() + PERM_TIMEOUT_S * 1000;
  }
  let remaining = Math.max(0, Math.ceil((permDeadlineMs - Date.now()) / 1000));
  const countdownEl = body.querySelector('.perm-countdown');
  if (countdownEl) {
    countdownEl.textContent = PDC.t('gui.perm.countdown', { seconds: remaining },
      'Time left: ' + remaining + 's');
    permCountdownTimer = setInterval(() => {
      remaining = Math.max(0, remaining - 1);
      if (countdownEl.textContent !== undefined) {
        countdownEl.textContent = PDC.t('gui.perm.countdown', { seconds: remaining },
          'Time left: ' + remaining + 's');
      }
      if (remaining <= 0 && permModal) {
        const m = permModal; permModal = null; permShownId = '';
        stopPermExtras(); m.close();
      }
    }, 1000);
  }
}

if (typeof window !== 'undefined') {
  window.addEventListener('online', () => {
    remoteOnline = true;
    syncRemoteControlState();
  });
  window.addEventListener('offline', () => {
    remoteOnline = false;
    syncRemoteControlState();
  });
}

export { PERM_LABELS, absorbRemoteStatus, decidePermission, mergePendingWithRemoteStatus, renderPermDiff, showPermissionModal, syncPermissionModal };
