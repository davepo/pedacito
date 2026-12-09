// pedacito gui view -- extracted from app.js; native ES module, no build.
// Shared state and actions live in ../app.js (one store, one PDC surface).
// Live permission broker modal (web, package install, shell, sensitive file,
// external read/write diff review, local service, mode escalation).

import { PDC, h, refreshState } from '../app.js';

// ------------------------------------------------ live permission broker ---
// A gated action (web fetch, pip install, unapproved shell/test command,
// sensitive file read) parks its worker thread server-side and surfaces here
// as `status.pending_permission`. The modal is the only way forward: one of
// the four buttons POSTs /api/permission/decide and the server releases the
// waiting thread (Allow Once / Allow for This Run / Always Allow /
// Deny & Redirect).
const PERM_LABELS = {
  web: 'Web Access', package_install: 'Package Install',
  shell: 'Shell Command', sensitive_file: 'Sensitive File Read',
  external_read: 'External Folder Read',
  external_write: 'External File Write',
  local_service: 'Local Service Access',
  mode_escalation: 'Mode Escalation',
};
let permModal = null, permShownId = '';

function renderPermDiff(diffText) {
  const lines = String(diffText || '').replace(/\r\n/g, '\n').split('\n');
  return h('pre', { class: 'perm-diff' },
    lines.map((line) => {
      let cls = 'perm-diff-ctx';
      if (line.startsWith('+++') || line.startsWith('---') || line.startsWith('@@')) {
        cls = 'perm-diff-hunk';
      } else if (line.startsWith('+')) {
        cls = 'perm-diff-add';
      } else if (line.startsWith('-')) {
        cls = 'perm-diff-del';
      }
      return h('span', { class: 'perm-diff-line ' + cls, text: line + '\n' });
    })
  );
}

function decidePermission(id, decision) {
  if (permModal) { const m = permModal; permModal = null; permShownId = ''; m.close(); }
  // A remote/PWA session approves/denies through the remote permission endpoint
  // (read-only mode still permits it); the local GUI uses the loopback route.
  const path = PDC.remote ? '/api/remote/permission' : '/api/permission/decide';
  PDC.api(path, { id: id, decision: decision }).then(() => refreshState());
}

function syncPermissionModal(s) {
  const pp = s.pending_permission || null;
  if (pp && pp.id !== permShownId) {          // a new request: open the modal
    permShownId = pp.id;
    showPermissionModal(pp);
  } else if (!pp && permShownId) {            // answered/timed out: close it
    permShownId = '';
    if (permModal) { const m = permModal; permModal = null; m.close(); }
  }
}

function showPermissionModal(pp) {
  const cat = pp.category || '';
  const isExtWrite = cat === 'external_write';
  const isLocalSvc = cat === 'local_service';
  const special = cat === 'external_read' ? 'external_read'
    : cat === 'mode_escalation' ? 'mode_escalation'
    : isExtWrite ? 'external_write'
    : isLocalSvc ? 'local_service' : null;
  const label = special
    ? PDC.t('gui.perm.' + special, null, PERM_LABELS[special])
    : (PERM_LABELS[cat] || cat);

  const children = [
    h('div', { class: 'perm-badge pb-' + cat, text: label }),
    h('p', { class: 'perm-sum', text: pp.action_summary || 'The model requests this action.' }),
    pp.reason ? h('p', { class: 'perm-why' }, h('b', { text: 'Why: ' }), pp.reason) : null,
  ];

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
    if (pp.always_allow_blocked) {
      const whyBlocked = pp.always_allow_block_reason || 'protected host path';
      children.push(h('p', {
        class: 'perm-blocked-note',
        text: PDC.t('gui.perm.external_write_blocked', { reason: whyBlocked },
          'Always Allow is blocked for this path (' + whyBlocked + '). You can still approve this single edit.')
      }));
    }
    children.push(h('p', {
      class: 'perm-risk',
      text: PDC.t('gui.perm.external_write_hint', null,
        'Diff-gated write outside the project root. A preimage backup is captured first so /undo can revert it.')
    }));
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
  } else {
    children.push(h('pre', { class: 'perm-detail', text: pp.detail || '(no target shown)' }));
    children.push(special
      ? h('p', { class: 'perm-risk', text: PDC.t('gui.perm.' + special + '_hint', null, '') })
      : h('p', { class: 'perm-risk', text: 'Risk: ' + (pp.risk_level || 'medium') +
        ' \u00B7 the run is paused until you decide. Deny & Redirect tells the ' +
        'model to proceed with local project files only.' }));
  }

  const body = h('div', { class: 'perm' }, children);
  const btn = (label, decision, extra) => Object.assign(
    { label: label, stay: true,
      onclick: () => { PDC.decidePermission(pp.id, decision); return false; } },
    extra || {});

  let buttons;
  if (isExtWrite) {
    buttons = [
      btn(PDC.t('gui.perm.external_write.allow_once', null, 'Allow This Edit'),
        'allow_once', { primary: true }),
    ];
    if (!pp.always_allow_blocked) {
      buttons.push(btn(
        PDC.t('gui.perm.external_write.allow_session', null, 'Allow Folder for Session'),
        'allow_session', {}));
      buttons.push(btn(
        PDC.t('gui.perm.external_write.allow_always', null, 'Always Allow Folder'),
        'allow_always', {}));
    }
    buttons.push(btn(PDC.t('gui.perm.deny', null, 'Deny & Redirect'),
      'deny', { danger: true }));
  } else if (isLocalSvc) {
    buttons = [
      btn(PDC.t('gui.perm.local_service.allow_once', null, 'Allow Once'),
        'allow_once', { primary: true }),
      btn(PDC.t('gui.perm.local_service.allow_session', null, 'Allow for Session'),
        'allow_session', {}),
      btn(PDC.t('gui.perm.deny', null, 'Deny & Redirect'),
        'deny', { danger: true }),
    ];
  } else {
    buttons = [
      btn(PDC.picardText('Allow Once'), 'allow_once', { primary: true, title: PDC.picardTitle('Allow Once') }),
      btn('Allow for This Run', 'allow_run', {}),
      btn('Always Allow', 'allow_always', {}),
    ];
    // Scoped persistence: "Allow '<pattern>' in this project" writes a
    // shell_allowlist_by_project rule, so this command family never asks
    // again here (installs/shells never get a suggestion).
    if (pp.suggested_pattern && pp.project_root) {
      buttons.push(btn(PDC.t('gui.perm.allow_project', { pattern: pp.suggested_pattern },
        "Allow '" + pp.suggested_pattern + "' in this project"), 'allow_project', {}));
    }
    buttons.push(btn('Deny & Redirect', 'deny', { danger: true }));
  }
  permModal = PDC.modal('Permission requested', body, buttons,
    { narrow: !(isExtWrite && pp.diff_preview), locked: true, onClose: () => { permModal = null; permShownId = ''; } });
}

export { PERM_LABELS, decidePermission, renderPermDiff, showPermissionModal, syncPermissionModal };
