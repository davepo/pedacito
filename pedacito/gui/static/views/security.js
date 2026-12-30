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

// ---- On-demand Security Mode scan modal (Slice 5B + 6B) --------------------
// Strictly on-demand (Invariant 7: zero default-screen widgets). The modal is
// defensive-only: a local posture scan (POST /api/security/mode-scan) plus an
// authorized LAN scan (POST /api/security/lan-scan) of loopback / RFC1918 /
// Tailscale targets, offline by default. Both scans refuse to run until the
// user has explicitly confirmed the scope with a checkbox. Baseline diff,
// remediation, export and hosted review are strictly preview-then-consent:
// every action is an explicit HTTP call, and the server refuses anything sent
// without `consent: true`. The report is rendered as plain text nodes (HTM
// escapes every `${}`), so no report field can inject HTML.
const SECURITY_SCAN_API = '/api/security/mode-scan';
const SECURITY_LAN_API = '/api/security/lan-scan';
const SECURITY_LAN_DIFF_API = '/api/security/lan-diff';
const SECURITY_REMEDIATION_PREVIEW_API = '/api/security/remediation-preview';
const SECURITY_REMEDIATE_API = '/api/security/remediate';
const SECURITY_EXPORT_PREVIEW_API = '/api/security/export-preview';
const SECURITY_EXPORT_API = '/api/security/export';
const SECURITY_REVIEW_PREVIEW_API = '/api/security/hosted-review-preview';
const SECURITY_REVIEW_API = '/api/security/hosted-review';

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

// Severity ranking for the report: Critical > High > Medium > Low > Info.
const SEVERITY_ORDER = { critical: 0, high: 1, medium: 2, low: 3, info: 4 };

function severityKey(sev) {
  const s = String(sev || '').trim().toLowerCase();
  return Object.prototype.hasOwnProperty.call(SEVERITY_ORDER, s) ? s : 'info';
}

function sortFindings(list) {
  return (list || []).slice().sort((a, b) => (
    SEVERITY_ORDER[severityKey(a && a.severity)] - SEVERITY_ORDER[severityKey(b && b.severity)]
  ));
}

// Plain-language risk explanation: prefer the backend-provided
// `risk_explanation`, then the current-locale field, then the other locale.
function riskText(item) {
  const f = item || {};
  if (f.risk_explanation) return String(f.risk_explanation);
  return String((PDC.lang === 'es' ? f.risk_es : f.risk_en)
    || f.risk_en || f.risk_es || '');
}

// Exact observed evidence/detail, joined as plain text (never HTML).
function evidenceText(item) {
  const f = item || {};
  const parts = [];
  if (f.evidence && String(f.evidence) !== String(f.detail || '')) {
    parts.push(String(f.evidence));
  }
  if (f.detail) parts.push(String(f.detail));
  return parts.join('\n');
}

function previewText(preview) {
  if (preview == null) return '';
  if (typeof preview === 'string') return preview;
  try { return JSON.stringify(preview, null, 2); } catch (_) { return String(preview); }
}

function scanFindingRow(f, i, t) {
  const item = f || {};
  const sev = severityKey(item.severity);
  const ev = evidenceText(item);
  const risk = riskText(item);
  return html`
    <li key=${'smf:' + i} class="security-row sm-finding">
      <div class="sm-finding-head">
        <span class="sm-sev sm-sev-${sev}">${sev}</span>
        <b>${String(item.title || item.category || 'Finding')}</b>
        ${item.category ? html`<span class="mask">[${String(item.category)}]</span>` : null}
        <span class="muted small-text">${scanStatusLabel(item.status)}</span>
      </div>
      ${ev ? html`<div class="sm-evidence"><span class="muted small-text">${t('evidence', 'Evidence')}:</span> ${ev}</div>` : null}
      ${risk ? html`<div class="sm-risk"><span class="muted small-text">${t('risk', 'Risk')}:</span> ${risk}</div>` : null}
      ${item.remediation ? html`<div class="tip"><span class="muted small-text">${t('remediation', 'Remediation')}:</span> ${String(item.remediation)}</div>` : null}
    </li>`;
}

function diffListRow(value, i) {
  return html`<li key=${'d:' + i} class="security-row sm-diff-row"><code>${String(value)}</code></li>`;
}

function SecurityModeView() {
  const t = (k, fallback) => PDC.t('gui.securityMode.' + k, null, fallback);
  const [local, setLocal] = useState(true);
  const [offline, setOffline] = useState(true);
  const [confirmScope, setConfirmScope] = useState(false);
  const [targets, setTargets] = useState('');
  const [busy, setBusy] = useState('');
  const [report, setReport] = useState(null);
  const [err, setErr] = useState('');
  const [saveBaseline, setSaveBaseline] = useState(false);
  const [diff, setDiff] = useState(null);
  // Remediation / export / hosted review: preview first, consent second.
  const [remPlan, setRemPlan] = useState(null);
  const [remConsent, setRemConsent] = useState(false);
  const [expPreview, setExpPreview] = useState(null);
  const [expConsent, setExpConsent] = useState(false);
  const [revPreview, setRevPreview] = useState(null);
  const [revConsent, setRevConsent] = useState(false);
  const [revDeclined, setRevDeclined] = useState(false);

  const targetList = splitScanTargets(targets);
  const findings = sortFindings((report && report.findings) || []);
  const summaryText = scanSummaryText(report);

  // One shared caller: PDC.api resolves (it does not reject) on HTTP 4xx/5xx
  // JSON such as {ok:false, detail}, so every handler must check j.ok
  // explicitly or a refused action looks like a dead click.
  const call = (api, body, onOk) => {
    if (busy) return;
    PDC.api(api, body).then((j) => {
      setBusy('');
      if (!j || j.ok === false) {
        const msg = (j && (j.detail || j.error)) || 'The request was refused.';
        setErr(msg);
        PDC.toast(msg, true);
        return;
      }
      setErr('');
      onOk(j);
    }, () => {
      setBusy('');
      setErr('The GUI server did not answer.');
      PDC.toast('The GUI server did not answer.', true);
    });
  };

  // Scope confirmation is mandatory for BOTH scans: the guard here mirrors the
  // backend refusals, so an unconfirmed scope never reaches the server.
  const scopeGuard = () => {
    if (!confirmScope) {
      PDC.toast(t('error_scope', 'Refusing to scan: check the explicit scope confirmation first.'), true);
      return false;
    }
    setErr('');
    return true;
  };

  // Local scan (Slice 5B behavior preserved: mode-scan, inline handler so the
  // scope gate provably precedes the API call).
  const run = () => {
    if (busy) return;
    if (!confirmScope) {
      PDC.toast(t('error_scope', 'Refusing to scan: check the explicit scope confirmation first.'), true);
      return;
    }
    setBusy('scan');
    setErr('');
    PDC.api(SECURITY_SCAN_API, {
      local: !!local,
      targets: targetList,
      confirm_scope: true,
      offline: !!offline,
    }).then((j) => {
      setBusy('');
      if (!j || j.ok === false) {
        const msg = (j && (j.detail || j.error)) || 'The scan could not run.';
        setErr(msg);
        PDC.toast(msg, true);
        return;
      }
      setReport((j && j.report) || {});
    }, () => {
      setBusy('');
      setErr('The GUI server did not answer.');
      PDC.toast('The GUI server did not answer.', true);
    });
  };

  // Authorized LAN scan (local scan above keeps using mode-scan).
  const runLan = (withBaseline) => {
    if (busy || !scopeGuard()) return;
    setBusy('lan');
    call(SECURITY_LAN_API, {
      targets: targetList,
      confirm_scope: true,
      offline: !!offline,
      save_baseline: !!(withBaseline || saveBaseline),
    }, (j) => {
      setReport((j && j.report) || {});
      if (withBaseline) {
        PDC.toast(t('baseline_save', 'Save baseline') + ' \u2713');
        setSaveBaseline(false);
      }
    });
  };

  const showDiff = () => {
    if (busy) return;
    setBusy('diff');
    call(SECURITY_LAN_DIFF_API, {}, (j) => setDiff((j && j.diff) || {}));
  };

  const previewRemediation = () => {
    if (busy) return;
    setBusy('rem-preview');
    call(SECURITY_REMEDIATION_PREVIEW_API, {}, (j) => {
      setRemPlan((j && j.actions) || []);
      setRemConsent(false);
    });
  };

  const applyRemediation = () => {
    if (busy) return;
    if (!remConsent) {
      PDC.toast(t('consent_required', 'Tick the consent box first \u2014 nothing changes without it.'), true);
      return;
    }
    setBusy('rem-apply');
    call(SECURITY_REMEDIATE_API, {
      consent: true,
      action_ids: (remPlan || []).map((a) => a && a.id).filter(Boolean),
    }, (j) => {
      const applied = j && Array.isArray(j.results)
        ? j.results.filter((r) => r && r.applied).length
        : (remPlan || []).length;
      setRemPlan(null);
      setRemConsent(false);
      PDC.toast(applied
        ? t('remediation_apply', 'Apply') + ': ' + applied
        : t('applied_none', 'Nothing was applied.'));
    });
  };

  const previewExport = () => {
    if (busy) return;
    setBusy('exp-preview');
    call(SECURITY_EXPORT_PREVIEW_API, {}, (j) => {
      setExpPreview(j && j.preview != null ? j.preview : '');
      setExpConsent(false);
    });
  };

  const runExport = () => {
    if (busy) return;
    if (!expConsent) {
      PDC.toast(t('consent_required', 'Tick the consent box first \u2014 nothing changes without it.'), true);
      return;
    }
    setBusy('export');
    call(SECURITY_EXPORT_API, { consent: true, redacted: true, format: 'json' }, (j) => {
      const where = (j && (j.path || j.written)) || '';
      PDC.toast(t('export_run', 'Export') + (where ? ': ' + String(where) : ' \u2713'));
      setExpConsent(false);
    });
  };

  const previewReview = () => {
    if (busy) return;
    setBusy('rev-preview');
    call(SECURITY_REVIEW_PREVIEW_API, {}, (j) => {
      setRevPreview(j && j.preview != null ? j.preview : '');
      setRevConsent(false);
      setRevDeclined(false);
    });
  };

  const declineReview = () => {
    setRevDeclined(true);
    setRevConsent(false);
    setRevPreview(null);
  };

  const runReview = () => {
    if (busy) return;
    if (!revConsent) {
      setRevDeclined(true);
      PDC.toast(t('consent_required', 'Tick the consent box first \u2014 nothing changes without it.'), true);
      return;
    }
    setBusy('review');
    call(SECURITY_REVIEW_API, { consent: true }, (j) => {
      setRevDeclined(false);
      const calls = j && j.network_calls != null ? String(j.network_calls) : '';
      PDC.toast(t('hosted_review', 'Hosted review') + (calls ? ' \u00B7 ' + calls : ' \u2713'));
      setRevConsent(false);
    });
  };

  const diffSection = diff ? html`
    <ul class="security-list sm-diff-list">
      ${(diff.new_hosts || []).length ? html`
        <li class="security-row"><b>${t('diff_new_hosts', 'New hosts')}</b>
          <ul class="security-list">${diff.new_hosts.map(diffListRow)}</ul></li>` : null}
      ${((diff.newly_opened_ports || []).length || (diff.new_ports || []).length) ? html`
        <li class="security-row"><b>${t('diff_new_ports', 'Newly opened ports')}</b>
          <ul class="security-list">${(diff.newly_opened_ports || diff.new_ports || []).map(diffListRow)}</ul></li>` : null}
      ${(diff.changed_certs || []).length ? html`
        <li class="security-row"><b>${t('diff_changed_certs', 'Changed certificates')}</b>
          <ul class="security-list">${diff.changed_certs.map(diffListRow)}</ul></li>` : null}
      ${(diff.resolved_findings || []).length ? html`
        <li class="security-row"><b>${t('diff_resolved', 'Resolved findings')}</b>
          <ul class="security-list">${diff.resolved_findings.map(diffListRow)}</ul></li>` : null}
      ${(diff.new_findings || []).length ? html`
        <li class="security-row"><b>${t('findings', 'Findings')}</b>
          <ul class="security-list">${diff.new_findings.map((f, i) => scanFindingRow(f, i, t))}</ul></li>` : null}
      <li class="security-row muted small-text">
        ${t('summary', 'Summary')}: ${diff.unchanged != null ? String(diff.unchanged) : '0'}
      </li>
      ${!((diff.new_hosts || []).length || (diff.newly_opened_ports || []).length
        || (diff.new_ports || []).length || (diff.changed_certs || []).length
        || (diff.resolved_findings || []).length || (diff.new_findings || []).length)
        ? html`<li class="security-row">${t('diff_none', 'No changes since the saved baseline.')}</li>` : null}
    </ul>` : null;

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
          ${busy === 'scan' ? t('scanning', 'Scanning\u2026') : t('scan', 'Run scan')}
        </button>
        ${busy ? html`<button class="ghost" onClick=${() => setBusy('')}>${t('cancel', 'Cancel')}</button>` : null}
      </div>
      <div class="note-box sm-section sm-lan">
        <b>${t('lan_title', 'Authorized LAN scan')}</b>
        <label class="sm-check">
          <input type="checkbox" checked=${saveBaseline} onInput=${(e) => setSaveBaseline(!!e.target.checked)} />
          <span>${t('baseline_save', 'Save baseline')}</span>
          <span class="muted small-text">${t('baseline_title', 'Baseline diff')}</span>
        </label>
        <div class="row sm-actions">
          <button disabled=${!confirmScope || !!busy} onClick=${() => runLan(false)}>
            ${busy === 'lan' ? t('scanning', 'Scanning\u2026') : t('lan_scan', 'LAN scan')}
          </button>
        </div>
      </div>
      ${err ? html`<div class="note-box err" role="alert">${err}</div>` : null}
      ${report ? html`
        <div class="note-box sm-report">
          <b>${t('summary', 'Summary')}</b>
          <div>${summaryText || '\u2014'}</div>
        </div>
        <div class="security-head">
          <b>${t('findings', 'Findings')}</b>
          <span class="muted small-text">${t('severity', 'Severity')}: Critical \u2192 Info</span>
          <span class="muted small-text grow">${findings.length}</span>
        </div>
        ${findings.length ? html`
          <ul class="security-list sm-list">${findings.map((f, i) => scanFindingRow(f, i, t))}</ul>`
          : html`<div class="tip">${t('none', 'No findings \u2014 the scanned surface looks clean.')}</div>`}
        <details class="sm-section">
          <summary>${t('baseline_title', 'Baseline diff')}</summary>
          <div class="row sm-actions">
            <button class="small" disabled=${!confirmScope || !!busy} onClick=${() => runLan(true)}>
              ${t('baseline_save', 'Save baseline')}
            </button>
            <button class="small" disabled=${!!busy} onClick=${showDiff}>
              ${busy === 'diff' ? t('scanning', 'Scanning\u2026') : t('baseline_diff', 'Show diff')}
            </button>
          </div>
          ${diffSection}
        </details>`
        : null}
      <details class="sm-section">
        <summary>${t('remediate', 'Remediation')}</summary>
        <div class="tip">${t('no_auto_remediation', 'No automatic remediation \u2014 nothing is changed without your explicit consent.')}</div>
        <div class="row sm-actions">
          <button class="small" disabled=${!!busy} onClick=${previewRemediation}>
            ${busy === 'rem-preview' ? t('scanning', 'Scanning\u2026') : t('remediation_preview', 'Remediation plan')}
          </button>
          ${remPlan && remPlan.length ? html`
            <button class="small" disabled=${!!busy} onClick=${applyRemediation}>
              ${busy === 'rem-apply' ? t('remediating', 'Remediating\u2026') : t('remediation_apply', 'Apply')}
            </button>` : null}
        </div>
        ${remPlan && remPlan.length ? html`
          <ul class="security-list sm-list">
            ${remPlan.map((a, i) => html`
              <li key=${'rem:' + (a && a.id || i)} class="security-row sm-finding">
                <div class="sm-finding-head">
                  <span class="sm-sev sm-sev-${severityKey(a && a.severity)}">${severityKey(a && a.severity)}</span>
                  <b>${String((a && a.title) || (a && a.id) || 'Action')}</b>
                  ${a && a.applied ? html`<span class="muted small-text">${scanStatusLabel('ok')}</span>` : null}
                </div>
                ${a && a.description ? html`<div>${String(a.description)}</div>` : null}
                ${a && a.manual_steps ? html`<div class="sm-evidence"><span class="muted small-text">${t('remediation', 'Remediation')}:</span> ${String(a.manual_steps)}</div>` : null}
                ${a && a.command_preview ? html`<div class="sm-evidence"><code>${String(a.command_preview)}</code></div>` : null}
              </li>`)}
          </ul>
          <label class="sm-check sm-consent">
            <input type="checkbox" checked=${remConsent} onInput=${(e) => setRemConsent(!!e.target.checked)} />
            <span>${t('remediation_consent', 'I consent to applying the selected remediation steps.')}</span>
          </label>` : null}
        <div class="muted small-text">${t('remediation_note', 'The plan is a preview only; applying requires the consent checkbox above.')}</div>
      </details>
      <details class="sm-section">
        <summary>${t('export_title', 'Redacted export')}</summary>
        <div class="row sm-actions">
          <button class="small" disabled=${!!busy} onClick=${previewExport}>
            ${busy === 'exp-preview' ? t('scanning', 'Scanning\u2026') : t('export_preview', 'Preview export')}
          </button>
          ${expPreview != null ? html`
            <button class="small" disabled=${!!busy} onClick=${runExport}>
              ${busy === 'export' ? t('scanning', 'Scanning\u2026') : t('export_run', 'Export')}
            </button>` : null}
        </div>
        ${expPreview != null ? html`
          <div class="sm-redacted">${t('export_redacted', 'Preview is redacted.')}</div>
          <pre class="sm-preview">${previewText(expPreview)}</pre>
          <label class="sm-check sm-consent">
            <input type="checkbox" checked=${expConsent} onInput=${(e) => setExpConsent(!!e.target.checked)} />
            <span>${t('export_consent', 'I consent to writing the redacted export file.')}</span>
          </label>` : null}
      </details>
      <details class="sm-section">
        <summary>${t('hosted_review', 'Hosted review')}</summary>
        <div class="tip">${t('export_redacted', 'Preview is redacted.')}</div>
        <div class="row sm-actions">
          <button class="small" disabled=${!!busy} onClick=${previewReview}>
            ${busy === 'rev-preview' ? t('scanning', 'Scanning\u2026') : t('hosted_review_preview', 'Preview review payload')}
          </button>
          ${revPreview != null ? html`
            <button class="small" disabled=${!!busy} onClick=${runReview}>${t('hosted_review', 'Hosted review')}</button>` : null}
          <button class="small ghost" disabled=${!!busy} onClick=${declineReview}>
            ${t('hosted_review_decline', 'Decline')}
          </button>
        </div>
        ${revPreview != null ? html`
          <div class="sm-redacted">${t('export_redacted', 'Preview is redacted.')}</div>
          <pre class="sm-preview">${previewText(revPreview)}</pre>
          <label class="sm-check sm-consent">
            <input type="checkbox" checked=${revConsent} onInput=${(e) => setRevConsent(!!e.target.checked)} />
            <span>${t('hosted_review_consent', 'I consent to sending the redacted review for analysis.')}</span>
          </label>` : null}
        ${revDeclined ? html`
          <div class="tip">${t('hosted_review_declined', 'Declined: nothing was sent \u2014 0 network calls made.')}</div>` : null}
      </details>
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
