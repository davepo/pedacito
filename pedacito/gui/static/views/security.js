// pedacito gui view -- Security Notice banner (in-flow, dismissible, never modal)
// plus the External Roots & Active Grants manager (F-09).

import { html, useEffect, useState } from '../vendor.js';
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
        if (j && j.ok) { setData(j); setAddValue(''); return; }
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
        <input class="grow" placeholder=${PDC.t('gui.security.roots_add_ph', null, '/path/to/folder')}
               value=${addValue} onChange=${(e) => setAddValue(e.target.value)} />
        <button class="small primary" disabled=${!!busy} onClick=${add}>${busy === 'add' ? 'Adding\u2026' : PDC.t('gui.security.roots_add', null, 'Add')}</button>
      </div>
    </details>`;
}

export { SecurityBanner, ExternalRoots };
