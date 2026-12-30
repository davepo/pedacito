// pedacito gui view -- Security Notice banner (in-flow, dismissible, never modal)
// plus the External Roots & Active Grants manager (F-09).

import { html, h, render, useEffect, useRef, useState } from '../vendor.js';
import { PDC, S, emit, refreshState } from '../app.js';

// ---- Non-blocking Security Notice banner -----------------------------------
// Shown above the workspace whenever /api/state reports unacknowledged
// secrets or unignored sensitive files. It never blocks the composer: every
// action is an explicit HTTP call, and Dismiss hides it for this page session.
function SecurityBanner() {
  const sec = S.status.security || {};
  const findings = sec.findings || [];
  const files = sec.unignored_sensitive_files || [];
  const showFindings = !S.ui.securityDismissed && (findings.length || files.length);
  const showRoots = !!S.status.root;
  const [busy, setBusy] = useState('');
  if (!showFindings && !showRoots) return null;
  // PDC.api resolves (it does not reject) on HTTP 4xx/5xx JSON such as
  // {ok:false, detail} from a denied ack, so every handler must check j.ok
  // explicitly or a refused action looks like a dead click.
  const ack = (fingerprint) => {
    if (busy) return;
    setBusy(fingerprint);
    PDC.api('/api/security/ack', { fingerprints: [fingerprint] })
      .then((j) => {
        setBusy('');
        if (!j || j.ok === false) {
          PDC.toast((j && j.detail) || 'Could not acknowledge that finding.', true);
          return;
        }
        refreshState();
      }, () => { setBusy(''); PDC.toast('Could not acknowledge that finding.', true); });
  };
  const ackAll = () => {
    if (busy) return;
    setBusy('all');
    PDC.api('/api/security/ack', { all: true })
      .then((j) => {
        setBusy('');
        if (!j || j.ok === false) {
          PDC.toast((j && j.detail) || 'Could not acknowledge findings.', true);
          return;
        }
        refreshState();
      }, () => { setBusy(''); PDC.toast('Could not acknowledge findings.', true); });
  };
  const gitignore = () => {
    if (busy) return;
    setBusy('gitignore');
    PDC.api('/api/security/gitignore', {})
      .then((j) => {
        setBusy('');
        if (!j || j.ok === false) {
          PDC.toast((j && (j.detail || j.error)) || 'Could not update .gitignore.', true);
          return;
        }
        PDC.toast('Added ' + ((j.added || []).join(', ') || '.env') + ' to .gitignore.');
        refreshState();
      }, () => { setBusy(''); PDC.toast('Could not update .gitignore.', true); });
  };
  return html`
    <div id="securityNotice" role="status" aria-live="polite">
      ${showFindings ? html`
        <div class="security-head">
          <span>\u26A0 ${PDC.t('gui.security.title', null, 'Security Notice')}</span>
          <span class="grow">${PDC.t('gui.security.desc', null, 'Potential credentials are present in this workspace. Nothing was sent or changed without your choice.')}</span>
          <button class="ghost small" title=${PDC.t('gui.security.dismiss_title', null, 'dismiss this notice for now')}
                  onClick=${() => { S.ui.securityDismissed = true; emit(); }}>${PDC.t('gui.dismiss', null, 'Dismiss')}</button>
        </div>
        ${findings.length ? html`
          <ul class="security-list">
            ${findings.map((f) => html`
              <li key=${f.fingerprint} class="security-row">
                <code>${f.file}:${f.line}</code>
                <span class="mask">[${f.kind}] ${f.masked_preview}</span>
                <button class="small" title=${PDC.t('gui.security.ack_title', null, 'ignore this exact key from now on')}
                        disabled=${!!busy}
                        onClick=${() => ack(f.fingerprint)}>${PDC.t('gui.security.ack', null, 'Acknowledge (Ignore)')}</button>
              </li>`)}
          </ul>
          ${findings.length > 1 ? html`
            <div class="security-actions">
              <button class="small" disabled=${!!busy} onClick=${ackAll}>${PDC.t('gui.security.ack_all', { count: findings.length }, 'Acknowledge all (' + findings.length + ')')}</button>
            </div>` : null}` : null}
        ${files.length ? html`
          <ul class="security-list">
            ${files.map((f) => html`
              <li key=${'file:' + f.file} class="security-row">
                <code>${f.file}</code>
                <span class="mask">${f.kind === 'unignored_env' ? PDC.t('gui.security.unignored_env', null, 'environment secrets file is not ignored by .gitignore') : PDC.t('gui.security.unignored_cred', null, 'credential file is not ignored by .gitignore')}</span>
              </li>`)}
          </ul>` : null}
        ${(sec.unignored_env || []).length ? html`
          <div class="security-actions">
            <button class="small primary" disabled=${!!busy} onClick=${gitignore}>${PDC.t('gui.security.add_gitignore', null, 'Add .env to .gitignore')}</button>
          </div>` : null}` : null}
      ${showRoots ? html`<${ExternalRoots} />` : null}
    </div>`;
}

// ---- External Roots & Active Grants manager (F-09) -------------------------
// Collapsible section listing configured `allowed_read_roots` /
// `allowed_write_roots` and the live session/project broker grants, each with
// a one-click Revoke, plus an add-root form persisted strictly to user config.
function ExternalRoots() {
  const [data, setData] = useState(null);
  const [loadErr, setLoadErr] = useState('');
  const [busy, setBusy] = useState('');
  const [addKind, setAddKind] = useState('read');
  const [addValue, setAddValue] = useState('');
  const addInputRef = useRef(null);

  // A failed load used to be swallowed with (() => {}), leaving the list
  // silently empty/stale. Surface it and offer a Retry instead.
  const load = () => {
    setLoadErr('');
    PDC.api('/api/external/roots').then((j) => {
      if (j && j.ok) { setData(j); setLoadErr(''); }
      else setLoadErr((j && (j.detail || j.error)) || 'Could not load external roots.');
    }, () => setLoadErr('The GUI server did not answer.'));
  };
  useEffect(() => { load(); }, [S.status.root]);

  const revoke = (kind, value, category, key) => {
    if (busy) return;
    setBusy('revoke:' + (key || value));
    PDC.api('/api/external/roots', { action: 'revoke', kind: kind, value: value, category: category || '', key: key || '' })
      .then((j) => {
        setBusy('');
        if (j && j.ok) { setData(j); return; }
        PDC.toast((j && (j.detail || j.error)) || 'Could not revoke.', true);
      }, () => { setBusy(''); PDC.toast('Could not revoke — the GUI server did not answer.', true); });
  };
  const add = () => {
    if (busy || !addValue.trim()) return;
    setBusy('add');
    PDC.api('/api/external/roots', { action: 'add', kind: addKind, value: addValue.trim() })
      .then((j) => {
        setBusy('');
        if (j && j.ok) {
          setData(j);
          setAddValue('');
          if (addInputRef.current) addInputRef.current.value = '';
          return;
        }
        PDC.toast((j && (j.detail || j.error)) || 'Could not add the root.', true);
      }, () => { setBusy(''); PDC.toast('Could not add the root — the GUI server did not answer.', true); });
  };

  const readRoots = (data && data.allowed_read_roots) || [];
  const writeRoots = (data && data.allowed_write_roots) || [];
  const grants = (data && data.grants) || [];
  const total = readRoots.length + writeRoots.length + grants.length;

  const rootRow = (value, kind) => html`
    <li key=${kind + ':' + value} class="security-row">
      <code>${value}</code>
      <button class="small" title=${PDC.t('gui.security.roots_revoke', null, 'Revoke')}
              disabled=${!!busy} onClick=${() => revoke(kind, value)}>${PDC.t('gui.security.roots_revoke', null, 'Revoke')}</button>
    </li>`;
  const grantRow = (g) => html`
    <li key=${'grant:' + g.category + ':' + g.key} class="security-row">
      <code>${g.key}</code>
      <span class="mask">${g.label || g.category} \u00B7 ${g.scope || 'session'}</span>
      <button class="small" title=${PDC.t('gui.security.roots_revoke', null, 'Revoke')}
              disabled=${!!busy} onClick=${() => revoke('grant', '', g.category, g.key)}>${PDC.t('gui.security.roots_revoke', null, 'Revoke')}</button>
    </li>`;

  return html`
    <details class="external-roots" id="externalRoots">
      <summary>${PDC.t('gui.security.roots_title', null, 'External Roots & Active Grants')}
        <span class="muted small-text">(${total})</span></summary>
      ${loadErr ? html`
        <div class="note-box err" role="alert">
          <div>${loadErr}</div>
          <div class="row" style="margin-top:6px">
            <button class="small" onClick=${load}>${PDC.t('common.retry', null, 'Retry')}</button>
          </div>
        </div>` : null}
      <div class="security-head">
        <b>${PDC.t('gui.security.roots_read', null, 'Allowed read roots')}</b>
        <span class="muted small-text grow">${readRoots.length}</span>
      </div>
      ${readRoots.length ? html`<ul class="security-list">${readRoots.map((r) => rootRow(r, 'read'))}</ul>`
        : html`<div class="tip">${PDC.t('gui.security.roots_none', null, 'No external roots configured.')}</div>`}
      <div class="security-head">
        <b>${PDC.t('gui.security.roots_write', null, 'Allowed write roots')}</b>
        <span class="muted small-text grow">${writeRoots.length}</span>
      </div>
      ${writeRoots.length ? html`<ul class="security-list">${writeRoots.map((r) => rootRow(r, 'write'))}</ul>` : null}
      <div class="security-head">
        <b>${PDC.t('gui.security.roots_grants', null, 'Active grants')}</b>
        <span class="muted small-text grow">${grants.length}</span>
      </div>
      ${grants.length ? html`<ul class="security-list">${grants.map(grantRow)}</ul>`
        : html`<div class="tip">${PDC.t('gui.security.roots_none', null, 'No external roots configured.')}</div>`}
      <div class="security-actions">
        <select onChange=${(e) => setAddKind(e.target.value)} value=${addKind}>
          <option value="read">${PDC.t('gui.security.roots_read', null, 'read')}</option>
          <option value="write">${PDC.t('gui.security.roots_write', null, 'write')}</option>
        </select>
        <input id="externalRootAddInput" class="grow" ref=${addInputRef}
               placeholder=${PDC.t('gui.security.roots_add_ph', null, '/path/to/folder')}
               autocomplete="off" spellcheck="false"
               value=${addValue} onInput=${(e) => setAddValue(e.target.value)}
               onKeyDown=${(e) => { if (e.key === 'Enter') { e.preventDefault(); add(); } }} />
        <button class="small primary" disabled=${!!busy} onClick=${add}>${busy === 'add' ? 'Adding\u2026' : PDC.t('gui.security.roots_add', null, 'Add')}</button>
      </div>
    </details>`;
}

// ---- On-demand Security Mode scan modal (Slice 5B) -------------------------
// Strictly on-demand (Invariant 7: zero default-screen widgets). The modal is
// defensive-only: a local posture scan of loopback / RFC1918 / Tailscale
// targets, offline by default, and it refuses to run until the user has
// explicitly confirmed the scope with a checkbox in the confirmation section.
// The report is rendered as plain text nodes (HTM escapes every `${}`), so no
// report field can inject HTML.
const SECURITY_SCAN_API = '/api/security/mode-scan';

function splitScanTargets(raw) {
  return String(raw || '').split(/[\s,;]+/).map((x) => x.trim()).filter(Boolean);
}

function scanStatusLabel(st) {
  const s = String(st || '').toLowerCase();
  if (s === 'ok' || s === 'pass') return PDC.t('gui.securityMode.status_ok', null, 'OK');
  if (s === 'warn' || s === 'warning' || s === 'fail') {
    return PDC.t('gui.securityMode.status_warn', null, 'Needs attention');
  }
  if (s === 'skipped') {
    return PDC.t('gui.securityMode.status_skipped', null, 'skipped \u2014 requires elevation');
  }
  return String(st || '');
}

function scanSummaryText(report) {
  const s = report && report.summary;
  if (typeof s === 'string') return s;
  if (s && typeof s === 'object') {
    return Object.keys(s).map((k) => k + ': ' + String(s[k])).join(' \u00B7 ');
  }
  return '';
}

function scanFindingRow(f, i) {
  const item = f || {};
  return html`
    <li key=${'smf:' + i} class="security-row sm-finding">
      <div class="sm-finding-head">
        <b>${String(item.title || item.category || 'Finding')}</b>
        <span class="mask">[${String(item.severity || '?')}${item.category ? ' \u00B7 ' + String(item.category) : ''}]</span>
        <span class="muted small-text">${scanStatusLabel(item.status)}</span>
      </div>
      ${item.detail ? html`<div>${String(item.detail)}</div>` : null}
      ${item.remediation ? html`<div class="tip">${String(item.remediation)}</div>` : null}
    </li>`;
}

function SecurityModeView() {
  const t = (k, fallback) => PDC.t('gui.securityMode.' + k, null, fallback);
  const [local, setLocal] = useState(true);
  const [offline, setOffline] = useState(true);
  const [confirmScope, setConfirmScope] = useState(false);
  const [targets, setTargets] = useState('');
  const [busy, setBusy] = useState(false);
  const [report, setReport] = useState(null);
  const [err, setErr] = useState('');

  const targetList = splitScanTargets(targets);
  const findings = (report && report.findings) || [];
  const summaryText = scanSummaryText(report);

  const run = () => {
    if (busy) return;
    if (!confirmScope) {
      PDC.toast(t('error_scope', 'Refusing to scan: check the explicit scope confirmation first.'), true);
      return;
    }
    setBusy(true);
    setErr('');
    PDC.api(SECURITY_SCAN_API, {
      local: !!local,
      targets: targetList,
      confirm_scope: true,
      offline: !!offline,
    }).then((j) => {
      setBusy(false);
      if (!j || j.ok === false) {
        const msg = (j && (j.detail || j.error)) || 'The scan could not run.';
        setErr(msg);
        PDC.toast(msg, true);
        return;
      }
      setReport((j && j.report) || {});
    }, () => {
      setBusy(false);
      setErr('The GUI server did not answer.');
      PDC.toast('The GUI server did not answer.', true);
    });
  };

  return html`
    <div class="security-scan-body">
      <div class="tip">${t('desc', 'Defensive-only: this scans your local machine and workspace to surface misconfigurations. Nothing is sent anywhere, nothing is changed, and remote networks are only touched if you allow it below.')}</div>
      <div class="note-box sm-scope" role="group" aria-label=${t('scope_title', 'Scan scope')}>
        <b>${t('scope_title', 'Scan scope')}</b>
        <div>${t('scope_desc', 'Only loopback (127.0.0.0/8, ::1), private LAN ranges (RFC1918) and Tailscale (100.64.0.0/10) addresses are permitted. Public or unrecognized targets are refused.')}</div>
        <label class="sm-check">
          <input type="checkbox" checked=${confirmScope} onInput=${(e) => setConfirmScope(!!e.target.checked)} />
          <span>${t('confirm', 'I confirm I own or am authorized to test every target listed above, and I understand this scan inspects only those systems.')}</span>
        </label>
      </div>
      <label class="sm-check">
        <input type="checkbox" checked=${local} onInput=${(e) => setLocal(!!e.target.checked)} />
        <span>${t('local', 'Scan this machine (local services & open ports)')}</span>
      </label>
      <div class="sm-field">
        <label for="securityTargetsInput">${t('targets_label', 'Targets (IPs, CIDRs or hostnames; comma separated)')}</label>
        <input id="securityTargetsInput" class="grow" type="text"
               placeholder=${t('targets_ph', 'e.g. 127.0.0.1, 192.168.1.0/24, 100.64.0.1')}
               autocomplete="off" spellcheck="false" value=${targets}
               onInput=${(e) => setTargets(e.target.value)} />
      </div>
      <label class="sm-check">
        <input type="checkbox" checked=${offline} onInput=${(e) => setOffline(!!e.target.checked)} />
        <span>${t('offline', 'Offline mode (no outbound connections)')}</span>
        <span class="muted small-text">${t('offline_note', 'Unchecking this allows the scan to contact the targets you listed. Nothing outside the permitted scope is ever contacted.')}</span>
      </label>
      <div class="row sm-actions">
        <button class="primary" disabled=${!confirmScope || busy} onClick=${run}>
          ${busy ? t('scanning', 'Scanning\u2026') : t('scan', 'Run scan')}
        </button>
        ${busy ? html`<button class="ghost" onClick=${() => setBusy(false)}>${t('cancel', 'Cancel')}</button>` : null}
      </div>
      ${err ? html`<div class="note-box err" role="alert">${err}</div>` : null}
      ${report ? html`
        <div class="note-box sm-report">
          <b>${t('summary', 'Summary')}</b>
          <div>${summaryText || '\u2014'}</div>
        </div>
        <div class="security-head">
          <b>${t('findings', 'Findings')}</b>
          <span class="muted small-text grow">${findings.length}</span>
        </div>
        ${findings.length ? html`
          <ul class="security-list sm-list">${findings.map(scanFindingRow)}</ul>`
          : html`<div class="tip">${t('none', 'No findings \u2014 the scanned surface looks clean.')}</div>`}`
        : null}
    </div>`;
}

// Opens the on-demand Security Mode modal (Tools/More menu, Command Palette).
export function openSecurityModeModal() {
  const mount = h('div', { class: 'security-scan' });
  PDC.modal(
    PDC.t('gui.securityMode.title', null, 'Security Mode'),
    mount,
    [{ label: PDC.t('gui.securityMode.close', null, 'Close') }],
    { onClose: () => { render(null, mount); } }
  );
  render(html`<${SecurityModeView} />`, mount);
}

export { SecurityBanner, ExternalRoots };
