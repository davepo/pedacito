import { PDC, S, callSettings, h, refreshState } from '../app.js';

export function downloadText(name, text) {
  const url = URL.createObjectURL(new Blob([text], { type: 'text/plain;charset=utf-8' }));
  h('a', { href: url, download: name }).click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

const t = key => PDC.t('gui.tools.' + key);
const dt = (key, vars, fallback) => PDC.t('gui.diag.' + key, vars || null, fallback);
const json = value => JSON.stringify(value, null, 2);
const pre = value => h('pre', { style: 'white-space:pre-wrap;overflow-wrap:anywhere', text: json(value) });
const first = (obj, ...keys) => {
  for (const k of keys) {
    const v = obj == null ? undefined : obj[k];
    if (v !== undefined && v !== null && v !== '') return v;
  }
  return undefined;
};
const listOf = v => (Array.isArray(v) ? v : (v == null || v === '' ? [] : [v]));

export function openDiagnostics() {
  const status = h('p', { role: 'status' });
  const output = h('div', {});
  const preview = h('div', {});
  const controls = h('fieldset', { style: 'border:0;min-width:0;padding:0' });
  async function run(request, show) {
    if (controls.disabled) return;
    const focus = document.activeElement;
    controls.disabled = true;
    status.textContent = PDC.t('common.loading');
    try {
      const result = await PDC.api('/api/models/diagnostics', request);
      if (!result.ok) { status.textContent = result.detail || PDC.t('errors.unknown'); return; }
      status.textContent = PDC.t('common.ok');
      show(result);
    } catch {
      status.textContent = PDC.t('errors.connection_failed');
    } finally {
      controls.disabled = false;
      if (document.activeElement === document.body && controls.isConnected) {
        (controls.contains(focus) ? focus : controls.querySelector('button')).focus();
      }
    }
  }
  function showReport({ report, doctor, scan }) {
    PDC.clear(output);
    output.append(h('button', { text: t('download'), onclick: () =>
      downloadText('diagnostics.json', json({ report, doctor, scan })) }));
    if (scan) output.append(pre(scan.servers));
    for (const f of doctor.findings) {
      const key = ['chat_templates', 'vram_fit', 'server_reachability'].includes(f.check) ? f.check : '';
      output.append(h('p', { class: 'note-box' }, h('b', { text: f.severity + ': ' + f.subject }),
        h('br'), key ? t(key) : f.message, h('br'), key ? f.message : f.action));
    }
    for (const p of report.profiles) {
      const fit = p.compatibility.headroom?.context_tokens_fit;
      const evidence = h('div', { role: 'status' });
      const card = h('section', { class: 'note-box' },
        h('b', { text: p.name + ' · ' + p.model }),
        h('p', { text: t('estimated') + ': ' + p.tier + ' · ' + t('context') + ': '
          + (fit?.value || '—') }),
        h('p', { text: t('measured') + ': ' + (p.fit ?? '—') + ' · '
          + (p.tok_per_s ?? '—') + ' tok/s · ' + p.status }),
        h('details', {}, h('summary', { text: t('compat') }), pre(p.compatibility)));
      if (p.trial) card.append(h('button', { text: t('trial'), onclick: async () => {
        if (!await PDC.confirm(t('trial') + ' — ' + p.name + '?', t('trial'))) return;
        run({ action: 'trial', profile: p.name, consent: true }, ({ trial }) => {
          evidence.textContent = `${trial.evidence.cases_passed}/${trial.evidence.cases_total} · ${trial.detail}`;
        });
      } }), evidence);
      output.append(card);
    }
    output.append(h('details', {}, h('summary', { text: t('roles') }),
      Object.entries(report.recommendations).map(([role, rec]) =>
        h('p', {}, h('b', { text: role + ': ' + (rec.name || '—') }), h('br'), rec.reason))));
    status.textContent = `${t('diagnostics')}: ${doctor.findings.length} · ${t('compat')}: ${report.profiles.length}`;
  }
  const file = h('input', { type: 'file', accept: '.json', onchange: async () => {
    PDC.clear(preview);
    const selected = file.files[0];
    if (!selected) return;
    let payload;
    try { payload = JSON.parse(await selected.text()); }
    catch { status.textContent = PDC.t('errors.invalid_value'); return; }
    run({ action: 'import', payload }, result => {
      preview.append(pre(result.preview));
      if (!result.preview.errors.length && Object.keys(result.preview.profiles).length) {
        preview.append(h('button', { text: t('addProfiles'), onclick: () =>
          run({ action: 'import', payload: result.preview, apply: true }, saved => {
            preview.replaceChildren(pre(saved.preview));
            refreshState();
          }) }));
      }
    });
  } });
  controls.append(h('div', { class: 'row', style: 'flex-wrap:wrap' },
    h('button', { text: PDC.t('gui.settings'), onclick: () => callSettings({ tab: 'profiles' }) }),
    h('button', { text: PDC.t('common.retry'), onclick: () => run({ action: 'report' }, showReport) }),
    h('button', { text: t('scan'), onclick: () => run({ action: 'scan' }, showReport) }),
    h('button', { text: dt('why_failed'), title: dt('why_failed_title'), onclick: openDiagnosisModal }),
    h('button', { text: dt('report.open'), title: dt('report.open_title'), onclick: openBugReport }),
    h('button', { text: t('exportProfiles'), onclick: () =>
      run({ action: 'export' }, r => downloadText('profiles.json', json(r.portable))) })),
  h('label', {}, t('importProfiles') + ' ', file), preview, output);
  PDC.modal(t('diagnostics'), h('div', {}, status, controls),
    [{ label: PDC.t('common.close') }], { wide: true });
  run({ action: 'report' }, showReport);
}

// ===========================================================================
// WP-9805A: structured failure diagnosis & redacted bug reports.
//
// One shared diagnostic record (failure class, observed facts, cited
// evidence, hypotheses, missing info, next safe read-only check, bounded
// timeline, recovery checks) plus an editable, rechecked, redacted bug
// report. Default diagnosis/report/recheck paths make 0 model calls and
// 0 network calls; hosted assistance is only ever sent after explicit
// one-use consent with an exact payload preview and a finite max cost cap.
// ===========================================================================

const CLASS_ORDER = ['setup_hardware', 'provider_network', 'model_output',
  'policy_refusal', 'budget', 'project_test_failure', 'extension',
  'suspected_pedacito_defect', 'unknown'];

const classLabel = (fc) => {
  const key = String(fc || '').trim();
  if (!key) return dt('class.unknown');
  return PDC.t('diag.class.' + key, null, key.replace(/_/g, ' '));
};

// Autopsy category (typed-event classifier) -> plan failure class. Only used
// when the server did not supply a structured `failure_class` itself.
const CATEGORY_CLASS = {
  permission_denial: 'policy_refusal',
  budget_stop: 'budget',
  test_regression: 'project_test_failure',
  flake: 'project_test_failure',
  timeout: 'provider_network',
  truncation: 'model_output',
  context_overflow: 'model_output',
  format_error: 'model_output',
  schema_rejection: 'model_output',
  api_hallucination: 'model_output',
  unread_edit: 'model_output',
  edit_failed: 'model_output',
  partial_batch: 'model_output',
  cancelled: 'unknown',
  unknown: 'unknown',
};

// Accept every reasonable field spelling the backend may use, so the UI keeps
// working as Slice 8A's response shapes evolve. The canonical names mirror
// `build_diagnostic_record` (failure_class, observed_facts, evidence_ids,
// hypotheses, missing_info, next_read_only_check, timeline).
function normalizeDiagnostic(raw) {
  const rec = (raw && typeof raw === 'object'
    && (raw.diagnostic || raw.diagnostic_record || raw.record || raw.diagnosis
      || raw.result)) || raw || {};
  const fcRaw = String(first(rec, 'failure_class', 'failure_class_id',
    'class', 'failure_category') || '').trim();
  const category = String(first(rec, 'category', 'autopsy_category') || '').trim();
  const fc = CLASS_ORDER.indexOf(fcRaw) >= 0 ? fcRaw
    : CATEGORY_CLASS[category] || (fcRaw || category || 'unknown');
  const timelineRaw = listOf(first(rec, 'timeline', 'bounded_timeline', 'events'));
  const nextCheck = first(rec, 'next_read_only_check', 'next_check',
    'next_safe_check', 'next_step', 'next_steps') || '';
  const evidenceIds = listOf(first(rec, 'evidence_ids', 'cited_evidence',
    'citations'));
  const identity = ['selected_action', 'run', 'session', 'worker', 'route',
    'tool'].filter((k) => rec[k] != null && rec[k] !== '')
    .map((k) => dt('field.' + k, null, k) + ': ' + String(rec[k]));
  return {
    failure_class: fc,
    category: category || fc,
    healthy: !!rec.healthy,
    calls: 'model_calls' in rec || 'network_calls' in rec
      ? dt('calls_note', { model: Number(rec.model_calls || 0),
        network: Number(rec.network_calls || 0) }) : '',
    identity,
    observed_facts: listOf(first(rec, 'observed_facts', 'facts', 'observations')),
    evidence: evidenceIds,
    evidence_lines: listOf(rec.evidence_lines),
    hypotheses: listOf(first(rec, 'hypotheses', 'hypothesis')),
    missing_info: listOf(first(rec, 'missing_info', 'missing_information',
      'missing')),
    next_check: nextCheck,
    recovery_checks: listOf(first(rec, 'recovery_checks', 'recovery',
      'recovery_steps')),
    timeline: timelineRaw,
    incomplete: !!(rec.incomplete || first(rec, 'log_incomplete')),
    last_known_good: first(rec, 'last_known_good', 'last_good', null),
  };
}

function bulletList(items, map) {
  const rows = (Array.isArray(items) ? items : []).map(map || (x => x));
  if (!rows.length) return null;
  return h('ul', { class: 'tr-list', style: 'margin:4px 0 4px 18px;padding:0' },
    rows.map((row, i) => h('li', { key: i, style: 'margin:2px 0' }, row)));
}

function renderDiagnostic(rec) {
  const d = normalizeDiagnostic(rec);
  const section = (title, body) => (body == null ? null
    : h('div', { style: 'margin:8px 0' }, h('b', { text: title }), body));
  const timelineRows = d.timeline.map((ev, i) => {
    if (typeof ev === 'object' && ev) {
      const id = first(ev, 'id', 'span_id', 'seq');
      const kind = first(ev, 'kind', 'event', 'action') || '';
      const cls = first(ev, 'failure_class', 'class') || '';
      return h('li', { key: i },
        id != null && id !== '' ? h('span', { class: 'mono', text: String(id) + ' ' }) : null,
        [kind, cls].filter(Boolean).map(String).join(' · '));
    }
    const when = first(ev, 't', 'at', 'time', 'ts', 'elapsed_ms');
    const what = first(ev, 'summary', 'kind', 'event', 'action', 'label')
      || label(ev);
    return h('li', { key: i },
      when != null && when !== '' ? h('span', { class: 'mono', text: String(when) + ' ' }) : null,
      String(what));
  });
  const nextCheck = typeof d.next_check === 'object' && d.next_check
    ? (first(d.next_check, 'description', 'label', 'command', 'check')
      || json(d.next_check))
    : d.next_check;
  return h('div', {},
    h('p', { class: 'note-box' },
      h('b', { text: dt('failure_class') + ': ' + classLabel(d.failure_class) }),
      d.calls ? h('span', { class: 'small-text muted', text: ' · ' + d.calls }) : null,
      d.incomplete ? h('br') : null,
      d.incomplete ? h('span', { class: 'small-text muted', text: dt('log_incomplete') }) : null),
    d.identity.length ? section(dt('identity'), h('div', { class: 'mono small-text', text: d.identity.join(' · ') })) : null,
    section(dt('observed_facts'), bulletList(d.observed_facts,
      f => (typeof f === 'object' && f ? String(first(f, 'text', 'fact', 'summary', 'label') || json(f)) : String(f)))),
    section(dt('evidence'), (d.evidence_lines.length || d.evidence.length)
      ? h('pre', { class: 'diffwrap', style: 'max-height:22vh;overflow:auto', text: (d.evidence_lines.length
        ? d.evidence_lines : d.evidence.map(e => (typeof e === 'object' && e
          ? (e.citation ? e.citation + ' — ' : '') + (e.evidence || e.summary || json(e))
          : String(e)))).join('\n') })
      : h('span', { class: 'muted small-text', text: dt('no_evidence') })),
    section(dt('hypotheses'), bulletList(d.hypotheses,
      x => (typeof x === 'object' && x ? String(first(x, 'text', 'summary', 'label') || json(x)) : String(x)))
      || h('span', { class: 'muted small-text', text: dt('none') })),
    section(dt('missing_info'), bulletList(d.missing_info,
      x => (typeof x === 'object' && x ? String(first(x, 'text', 'summary', 'label') || json(x)) : String(x)))
      || h('span', { class: 'muted small-text', text: dt('none') })),
    section(dt('next_check'), nextCheck
      ? h('div', { class: 'note-box small-text', text: String(nextCheck) })
      : h('span', { class: 'muted small-text', text: dt('none') })),
    section(dt('timeline'), timelineRows.length ? h('ol', { class: 'tr-steps', style: 'margin:4px 0 4px 18px' }, timelineRows)
      : h('span', { class: 'muted small-text', text: dt('no_timeline') })),
    section(dt('recovery'), bulletList(d.recovery_checks,
      x => (typeof x === 'object' && x ? String(first(x, 'description', 'label', 'check', 'text') || json(x)) : String(x)))
      || h('span', { class: 'muted small-text', text: dt('none') })));
}

const label = (v) => (typeof v === 'string' ? v : String((v && (v.label || v.text || v.name || v.id)) || JSON.stringify(v)));

// Structured diagnosis: POST the WP-9805A diagnostics action, fall back to the
// pre-existing /api/autopsy route when the structured action is unavailable.
async function fetchDiagnostic(runId) {
  const j = await PDC.api('/api/models/diagnostics',
    { action: 'diagnostic', run: runId || 'last' });
  if (j && j.ok) {
    const rec = (j.diagnostic || j.diagnostic_record || j.record || j.diagnosis
      || (j.autopsy ? { ...j.autopsy, ...j.diagnostic } : null));
    if (rec) return { rec: normalizeDiagnostic(rec), source: 'structured' };
  }
  const a = await PDC.api('/api/autopsy?run='
    + encodeURIComponent(runId || 'last'));
  if (a && a.ok) {
    const rec = normalizeDiagnostic({
      category: a.category,
      incomplete: a.incomplete,
      evidence: a.evidence,
      evidence_lines: a.evidence_lines,
      next_steps: (a.next_labels || []).length ? a.next_labels : a.next_steps,
    });
    return { rec, source: 'autopsy', label: a.label };
  }
  return { rec: null, detail: (j && j.detail) || (a && a.detail) || '' };
}

export function openDiagnosisModal() {
  const status = h('div', { class: 'muted small-text', style: 'margin:6px 0' });
  const body = h('div', {});
  const zeroNote = h('p', { class: 'small-text muted', text: dt('zero_calls') });
  PDC.modal(dt('title'), h('div', {}, zeroNote, status, body),
    [{ label: PDC.t('common.close') }], { wide: true });
  status.textContent = PDC.t('common.loading');
  fetchDiagnostic('').then(({ rec, source, detail }) => {
    if (!rec) {
      status.textContent = detail || PDC.t('errors.unknown');
      return;
    }
    status.textContent = source === 'structured'
      ? dt('source_structured') : dt('source_autopsy');
    PDC.clear(body);
    body.append(renderDiagnostic(rec));
    body.append(h('div', { class: 'row', style: 'margin-top:10px;flex-wrap:wrap' },
      h('button', { class: 'primary', text: dt('report.open'),
        onclick: () => openBugReport() })));
  }, () => {
    status.textContent = PDC.t('errors.connection_failed');
  });
}

// ------------------------------------------------------------- bug report ----

// Local fallback scrub, used only when the backend recheck action is not
// available yet (Slice 8A). It catches the same canaries the backend does:
// API-key-shaped tokens and private absolute paths (the open project root,
// home directories, and Windows user profiles).
function localRedactionPatterns() {
  const patterns = [
    [/\bsk-[A-Za-z0-9][A-Za-z0-9_-]{7,}\b/g, '[REDACTED-SECRET]'],
    [/\b(?:ghp|gho|github_pat|xoxb|xoxp|AKIA)[A-Za-z0-9_-]{10,}\b/g, '[REDACTED-SECRET]'],
    [/(?:\/(?:mnt|home|Users)\/[^\s"',;()<>\]]+|\/root\/[^\s"',;()<>\]]*)/g, '[REDACTED-PATH]'],
    [/[A-Za-z]:\\(?:Users|Documents and Settings)\\[^\s"',;()<>]*/g, '[REDACTED-PATH]'],
  ];
  const root = (S.status && S.status.root) || '';
  if (root) {
    const esc = root.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
    patterns.push([new RegExp(esc + '[^\\s"\',;()<>]*', 'g'), '[REDACTED-PATH]']);
  }
  return patterns;
}

function localRecheck(text) {
  let out = String(text || '');
  const counts = { secrets: 0, paths: 0 };
  for (const [re, replacement] of localRedactionPatterns()) {
    out = out.replace(re, (match) => {
      if (replacement === '[REDACTED-SECRET]') counts.secrets += 1;
      else counts.paths += 1;
      void match;
      return replacement;
    });
  }
  const scrubbed = counts.secrets + counts.paths;
  return { source: 'local', clean: scrubbed === 0, blocked: false,
    text: out, scrubbed: scrubbed, findings: [], counts };
}

// Post-edit redaction recheck (WP-9805A): always runs before copy/save/export.
// The backend recheck endpoint is authoritative; the local scrub is a
// fallback while Slice 8A's action is not deployed yet.
async function recheckRedaction(text) {
  try {
    const j = await PDC.api('/api/models/diagnostics',
      { action: 'recheck', text: String(text || '') });
    if (j && j.ok) {
      const findings = listOf(j.findings);
      const scrubbed = Number(first(j, 'scrubbed', 'count') ?? findings.length) || 0;
      return {
        source: 'backend',
        clean: !!j.clean && scrubbed === 0 && !findings.length,
        blocked: !!(j.blocked || j.refused),
        text: String(first(j, 'redacted_text', 'redacted', 'text', 'scrubbed') ?? text),
        scrubbed, findings,
      };
    }
  } catch (e) { void e; }
  return localRecheck(text);
}

function copyToClipboard(text) {
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(text).then(
      () => PDC.toast(PDC.t('gui.msg.copied', null, 'Copied')),
      () => PDC.toast(PDC.t('gui.debug_report.failed', null, 'Copy failed'), true));
    return;
  }
  const ta = h('textarea', { style: 'position:fixed;opacity:0' });
  ta.value = text;
  document.body.appendChild(ta);
  ta.select();
  try { document.execCommand('copy'); PDC.toast(PDC.t('gui.msg.copied', null, 'Copied')); }
  catch (e) { PDC.toast(PDC.t('gui.debug_report.failed', null, 'Copy failed'), true); }
  ta.remove();
}

function exportObject(value, name) {
  downloadText(name, typeof value === 'string' ? value : json(value));
}

export function openBugReport() {
  // Works without an active project too: the backend builds the offline
  // record with root=None (0 model / 0 network calls).
  const state = { format: 'md', filename: 'pedacito-debug-report.md', seq: 0 };
  const status = h('div', { class: 'muted small-text', style: 'margin:6px 0' });
  const area = h('textarea', {
    class: 'diffwrap', spellcheck: 'false',
    style: 'width:100%;min-height:46vh;resize:vertical;white-space:pre;overflow:auto',
    'aria-label': dt('report.editor_aria'),
    oninput: () => {
      status.textContent = dt('report.edit_hint');
      // An edit invalidates the exact-payload hosted consent (the consent
      // token is bound to the previewed payload hash on the server).
      invalidateHosted();
    },
  });
  const mdBtn = h('button', { class: 'small', text: dt('report.format_md'), onclick: () => setFormat('md') });
  const jsonBtn = h('button', { class: 'small', text: dt('report.format_json'), onclick: () => setFormat('json') });
  const paintFormat = () => {
    mdBtn.classList.toggle('on', state.format === 'md');
    jsonBtn.classList.toggle('on', state.format === 'json');
  };
  function setFormat(format) {
    state.format = format;
    paintFormat();
    generate();
  }
  async function generate() {
    const mine = ++state.seq;
    status.textContent = PDC.t('gui.debug_report.generating', null, 'Generating…');
    // Local-first: the GUI never requests model synthesis here. Model/LLM
    // help exists only in the separate explicit-consent hosted section.
    let j = await PDC.api('/api/models/diagnostics',
      { action: 'debug_report', run: 'last', format: state.format,
        use_model: false });
    if (!(j && j.ok)) {
      // Legacy route fallback (still local-first: model synthesis refused).
      j = await PDC.api('/api/debug-report', { run: 'last', use_model: false });
      if (j && j.ok) {
        // A fresh shallow copy, so `payload` never references the envelope
        // itself (a cycle would break the JSON export).
        j = { ...j, payload: { ...j } };
      }
    }
    if (mine !== state.seq) return;
    if (!j || !j.ok) {
      status.textContent = (j && j.detail)
        || PDC.t('gui.debug_report.failed', null, 'The bug report could not be generated.');
      return;
    }
    state.payload = j;
    state.filename = String(first(j, 'filename') || 'pedacito-debug-report.');
    if (!/\.(md|json|txt)$/.test(state.filename)) {
      state.filename += state.format === 'json' ? '.json' : '.md';
    } else if (state.format === 'json' && /\.md$/i.test(state.filename)) {
      state.filename = state.filename.replace(/\.md$/i, '.json');
    }
    const st = j.redaction_stats || {};
    if (state.format === 'json') {
      if (typeof j.json_text === 'string') area.value = j.json_text;
      else {
        const { markdown, ...shareable } = j.payload || j;
        void markdown;
        area.value = json(shareable);
      }
      if (typeof j.filename_json === 'string') state.filename = j.filename_json;
    } else {
      area.value = String(first(j, 'markdown', 'report_markdown', 'content')
        || (j.payload && j.payload.markdown) || '');
      if (typeof j.filename === 'string') state.filename = j.filename;
    }
    status.textContent = PDC.t('gui.debug_report.status', {
      model: j.model_status || 'skipped',
      redacted: st.redacted || 0, masked: st.masked || 0,
      home_paths: st.home_paths || 0, usernames: st.usernames || 0,
      headers: st.headers || 0,
    }, 'model: {model}');
  }
  // The gate: every export path rechecks the CURRENT (possibly user-edited)
  // text and blocks or scrubs newly introduced canaries/private paths.
  async function gate() {
    status.textContent = dt('report.rechecking');
    const text = area.value;
    const r = await recheckRedaction(text);
    if (r.blocked) {
      status.textContent = dt('report.recheck_blocked', { n: r.findings.length || r.scrubbed });
      return null;
    }
    if (!r.clean) {
      area.value = r.text;
      status.textContent = dt('report.recheck_scrubbed',
        { n: r.scrubbed, source: r.source === 'backend' ? dt('recheck_backend') : dt('recheck_local') });
      return r.text;
    }
    status.textContent = dt('report.recheck_ok',
      { source: r.source === 'backend' ? dt('recheck_backend') : dt('recheck_local') });
    return text;
  }
  const copyBtn = h('button', { class: 'small', text: PDC.t('gui.debug_report.copy', null, 'Copy'), onclick: async () => {
    const text = await gate();
    if (text != null && text) copyToClipboard(text);
    return false;
  } });
  const saveBtn = h('button', { class: 'small', text: PDC.t('gui.debug_report.save', null, 'Save'), onclick: async () => {
    const text = await gate();
    if (text != null && text) downloadText(state.filename, text);
    return false;
  } });
  const exportBtn = h('button', { class: 'small', text: dt('report.export_json'), onclick: async () => {
    const text = await gate();
    if (text == null || !text) return false;
    let parsed;
    try { parsed = JSON.parse(text); }
    catch (e) { status.textContent = dt('report.bad_json'); return false; }
    exportObject(parsed, state.filename.replace(/\.(md|json|txt)$/i, '') + '.json');
    return false;
  } });
  // --- hosted assistance: preview + explicit one-use consent + cost cap ----
  // Slice 8A contract: `hosted_preview` issues a one-use consent token bound
  // to the exact payload hash and the finite cap; `hosted_assist` consumes it
  // only when `consent is true` + a valid token + a finite cap are all sent.
  const hostedState = { token: '' };
  const hostedStatus = h('div', { class: 'muted small-text', style: 'margin:4px 0' });
  const hostedPreview = h('pre', { class: 'diffwrap', style: 'max-height:20vh;overflow:auto;display:none',
    text: '' });
  const hostedConsent = h('input', { type: 'checkbox' });
  const capInput = h('input', { type: 'number', min: '0.01', step: '0.01', value: '0.50',
    style: 'width:7em', 'aria-label': dt('hosted.max_cost') });
  function invalidateHosted(reason) {
    hostedState.token = '';
    hostedPreview.textContent = '';
    hostedPreview.dataset.payload = '';
    hostedPreview.style.display = 'none';
    hostedConsent.checked = false;
    sendBtn.disabled = true;
    if (reason) hostedStatus.textContent = reason;
  }
  const sendBtn = h('button', { class: 'small danger', text: dt('hosted.send_once'), disabled: true,
    onclick: async () => {
      if (!hostedConsent.checked) return false;
      const text = await gate();
      if (text == null || !text) return false;
      const cap = Number(capInput.value);
      if (!isFinite(cap) || cap <= 0) {
        hostedStatus.textContent = dt('hosted.bad_cap');
        return false;
      }
      hostedStatus.textContent = dt('hosted.sending');
      hostedConsent.checked = false;   // one-use: consent never persists
      sendBtn.disabled = true;
      const j = await PDC.api('/api/models/diagnostics',
        { action: 'hosted_assist', consent: true,
          preview_token: hostedState.token || undefined, max_cost: cap,
          run: 'last' });
      const used = j && (j.consent_consumed || j.live_calls > 0);
      if (j && j.ok) {
        hostedStatus.textContent = dt('hosted.sent', { detail:
          String(first(j, 'model_status') || '') + ' · '
          + (listOf(j.findings).length) });
      } else {
        hostedStatus.textContent = (j && (j.reason || j.detail))
          ? (dt('hosted.refused') + ' ' + String(j.reason || j.detail))
          : dt('hosted.unavailable');
      }
      hostedState.token = '';           // the token is one-use either way
      if (!used) sendBtn.disabled = !hostedConsent.checked;
      return false;
    } });
  hostedConsent.addEventListener('change', () => {
    sendBtn.disabled = !hostedConsent.checked || !hostedState.token;
  });
  const previewBtn = h('button', { class: 'small', text: dt('hosted.preview'), onclick: async () => {
    const text = await gate();
    if (text == null || !text) return false;
    hostedStatus.textContent = PDC.t('common.loading');
    const cap = Number(capInput.value);
    const j = await PDC.api('/api/models/diagnostics',
      { action: 'hosted_preview', text, max_cost: isFinite(cap) ? cap : undefined,
        run: 'last' });
    if (j && j.ok) {
      const payloadText = typeof j.payload_text === 'string' ? j.payload_text : '';
      const payload = payloadText
        || (first(j, 'payload_preview', 'payload', 'payload_json', 'preview')
          ?? text);
      hostedState.token = String(first(j, 'consent_token', 'consent_id') || '');
      hostedPreview.dataset.payload = typeof payload === 'string' ? '' : json(payload);
      hostedPreview.textContent = typeof payload === 'string' ? payload : json(payload);
      hostedPreview.style.display = '';
      const capShown = first(j, 'max_cost_usd', 'max_cost', 'cap');
      hostedStatus.textContent = dt('hosted.preview_ok',
        { bytes: String(hostedPreview.textContent.length),
          cap: capShown != null ? String(capShown) : (isFinite(cap) ? String(cap) : '—') });
      if (!j.max_cost_valid && j.max_cost_error) {
        hostedStatus.textContent = dt('hosted.bad_cap') + ' ' + j.max_cost_error;
        hostedState.token = '';
      }
      sendBtn.disabled = !hostedConsent.checked || !hostedState.token;
    } else {
      invalidateHosted((j && (j.reason || j.detail))
        ? (dt('hosted.unavailable') + ' — ' + String(j.reason || j.detail))
        : dt('hosted.unavailable'));
    }
    return false;
  } });
  const hosted = h('details', { style: 'margin-top:10px' },
    h('summary', { text: dt('hosted.title') }),
    h('div', { class: 'note-box small-text', style: 'margin:6px 0', text: dt('hosted.never_auto') }),
    h('div', { class: 'row', style: 'flex-wrap:wrap;gap:8px;align-items:center' },
      previewBtn,
      h('label', { class: 'small-text', style: 'display:flex;gap:6px;align-items:center' },
        dt('hosted.max_cost'), capInput),
      h('label', { class: 'small-text', style: 'display:flex;gap:6px;align-items:center' },
        hostedConsent, h('span', { text: dt('hosted.consent') })),
      sendBtn),
    hostedStatus, hostedPreview);
  const controls = h('div', { class: 'row', style: 'margin:8px 0;flex-wrap:wrap;gap:8px;align-items:center' },
    mdBtn, jsonBtn,
    h('button', { class: 'small', text: PDC.t('gui.debug_report.regenerate', null, 'Regenerate'), onclick: generate }),
    copyBtn, saveBtn, exportBtn);
  PDC.modal(dt('report.title'),
    h('div', {},
      h('div', { class: 'note-box small-text',
        text: PDC.t('gui.debug_report.privacy', null, 'Redacted locally. Nothing is sent automatically.') }),
      controls, status, area, hosted),
    [{ label: PDC.t('common.close') }], { wide: true });
  paintFormat();
  generate();
}

// app.js statically imports this module BEFORE it initializes `PDC`
// (the shared global object), so assigning at module-evaluation time
// would hit PDC's temporal dead zone and crash the page. Defer the two
// registrations to a microtask, which runs after app.js module init.
queueMicrotask(() => {
  PDC.openBugReport = openBugReport;
  PDC.openDiagnosis = openDiagnosisModal;
});
setTimeout(() => {  // safety net for environments without queueMicrotask
  if (!PDC.openBugReport) PDC.openBugReport = openBugReport;
  if (!PDC.openDiagnosis) PDC.openDiagnosis = openDiagnosisModal;
}, 0);
