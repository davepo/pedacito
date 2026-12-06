// pedacito gui view -- Security Notice banner (in-flow, dismissible, never modal).

import { html } from '../vendor.js';
import { PDC, S, emit, refreshState } from '../app.js';

// ---- Non-blocking Security Notice banner -----------------------------------
// Shown above the workspace whenever /api/state reports unacknowledged
// secrets or unignored sensitive files. It never blocks the composer: every
// action is an explicit HTTP call, and Dismiss hides it for this page session.
function SecurityBanner() {
  const sec = S.status.security || {};
  const findings = sec.findings || [];
  const files = sec.unignored_sensitive_files || [];
  if ((!findings.length && !files.length) || S.ui.securityDismissed) return null;
  const ack = (fingerprint) => {
    PDC.api('/api/security/ack', { fingerprints: [fingerprint] })
      .then(refreshState, () => PDC.toast('Could not acknowledge that finding.', true));
  };
  const ackAll = () => {
    PDC.api('/api/security/ack', { all: true })
      .then(refreshState, () => PDC.toast('Could not acknowledge findings.', true));
  };
  const gitignore = () => {
    PDC.api('/api/security/gitignore', {})
      .then((j) => { PDC.toast('Added ' + ((j.added || []).join(', ') || '.env') + ' to .gitignore.'); refreshState(); },
        () => PDC.toast('Could not update .gitignore.', true));
  };
  return html`
    <div id="securityNotice" role="status" aria-live="polite">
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
                      onClick=${() => ack(f.fingerprint)}>${PDC.t('gui.security.ack', null, 'Acknowledge (Ignore)')}</button>
            </li>`)}
        </ul>
        ${findings.length > 1 ? html`
          <div class="security-actions">
            <button class="small" onClick=${ackAll}>${PDC.t('gui.security.ack_all', { count: findings.length }, 'Acknowledge all (' + findings.length + ')')}</button>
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
          <button class="small primary" onClick=${gitignore}>${PDC.t('gui.security.add_gitignore', null, 'Add .env to .gitignore')}</button>
        </div>` : null}
    </div>`;
}

export { SecurityBanner };
