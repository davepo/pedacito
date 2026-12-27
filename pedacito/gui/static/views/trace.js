// pedacito gui view -- Execution Trace Inspector (WP-8001). Native ES module,
// no build. Loaded lazily the first time the Trace tab (or `?view=trace`)
// opens, so the first paint and the /api/state poll stay unchanged.
// Read-only: spans come from /api/trace already redacted server-side, and every
// payload reaches the page as text (text nodes), never innerHTML. Live SSE
// events (step/call/fold/verify/gate_error) extend the open hierarchy in place;
// `finish` reconciles the whole run once.
import { html, useEffect } from '../vendor.js';
import { PDC, S, emit } from '../app.js';

const tt = (key, fallback, vars) => PDC.t('gui.trace.' + key, vars || null, fallback);
const KINDS = ['all', 'llm_call', 'tool', 'gate', 'compaction', 'error'];
const KIND_NAMES = { all: 'All', llm_call: 'LLM', tool: 'Tools', gate: 'Gates', compaction: 'Compaction', error: 'Errors' };
const STATUS_ICON = { ok: '\u2713', warn: '\u26A0', error: '\u2715', paused: '\u275A\u275A' };
const LIVE_KIND = { step: 'turn', call: 'llm_call', fold: 'compaction', verify: 'gate', gate_error: 'gate', thinking_policy: 'gate', campaign_wp_thinking: 'gate', rate_limit_pause: 'llm_call' };
const haystacks = new WeakMap();

const num = (v) => Number(v) || 0;
const fmtMs = (ms) => (ms == null || isNaN(Number(ms)) ? '\u2014' : PDC.fmtInt(Math.round(Number(ms))) + ' ms');
const fmtN = (n) => (n == null ? '\u2014' : PDC.fmtInt(n));
const short = (s, n) => String(s || '').slice(0, n || 12);
const label = (v) => (typeof v === 'string' ? v : String((v && (v.label || v.text || v.name || v.id)) || JSON.stringify(v)));
const fmtStarted = (v) => {
  if (v == null || v === '') return '';
  const n = Number(v);
  if (!isFinite(n)) return String(v);
  const dt = new Date(n * 1000);
  return isNaN(dt.getTime()) ? '' : dt.toLocaleString();
};
const runId = (r) => String((r && (r.run_id || r.id)) || '');
const runLabel = (r) => [runId(r), r && r.started_at, r && r.model].filter(Boolean).map(String).join(' \u00B7 ');
const payloadText = (p) => {
  if (p == null) return '';
  try { return JSON.stringify(p, null, 2); } catch (e) { return String(p); }
};

function haystack(span) {
  let text = haystacks.get(span);
  if (text === undefined) {
    text = [span.kind, span.name, span.summary, span.status, span.prefix_hash, payloadText(span.payload)]
      .map((x) => String(x == null ? '' : x)).join('\n').toLowerCase();
    haystacks.set(span, text);
  }
  return text;
}

function passes(span, t) {
  const kind = t.kind || 'all';
  if (kind === 'error' ? span.status !== 'error' : (kind !== 'all' && span.kind !== kind)) return false;
  const q = (t.q || '').trim().toLowerCase();
  return !q || haystack(span).indexOf(q) >= 0;
}

// Parent/child index. Filtering keeps every matching span plus its ancestors,
// so a hit always shows where it sits in the hierarchy.
function buildTree(spans, t) {
  const byId = new Map(spans.map((s) => [s.span_id, s]));
  const parentOf = (s) => (s.parent_id != null && byId.has(s.parent_id) && s.parent_id !== s.span_id
    ? s.parent_id : null);
  const filtering = (t.kind && t.kind !== 'all') || !!(t.q || '').trim();
  let keep = null;
  if (filtering) {
    keep = new Set();
    spans.forEach((s) => {
      if (!passes(s, t)) return;
      let cur = s;
      while (cur && !keep.has(cur.span_id)) {
        keep.add(cur.span_id);
        const p = parentOf(cur);
        cur = p == null ? null : byId.get(p);
      }
    });
  }
  const kids = new Map();
  const roots = [];
  spans.forEach((s) => {
    if (keep && !keep.has(s.span_id)) return;
    const p = parentOf(s);
    if (p == null) roots.push(s);
    else {
      if (!kids.has(p)) kids.set(p, []);
      kids.get(p).push(s);
    }
  });
  const order = (arr) => arr.slice().sort((a, b) => num(a.start_ms) - num(b.start_ms));
  kids.forEach((arr, k) => kids.set(k, order(arr)));
  return { roots: order(roots), kids: kids, count: keep ? keep.size : spans.length };
}

function statusBadge(status) {
  const s = status || 'ok';
  return html`<span class=${'tr-badge tr-st-' + s}><span aria-hidden="true">${STATUS_ICON[s] || '\u2022'}</span> ${tt('status.' + s, s)}</span>`;
}

function toggle(set, id) {
  if (set.has(id)) set.delete(id); else set.add(id);
  emit();
}

// Semantic-routing telemetry (WP-8303): which router backend ran, the route or
// specialty it picked, its confidence, CPU latency and any fallback reason.
// Read from the run's routing block or a span payload; null when there is none.
function routingCard(r, compact) {
  if (!r || typeof r !== 'object') return null;
  const hasRouter = Boolean(r.backend || r.route || r.specialty || r.confidence != null || r.latency_ms != null || r.fallback_reason);
  if (!hasRouter) return null;
  const conf = r.confidence != null ? Number(r.confidence).toFixed(2) : '\u2014';
  const lat = r.latency_ms != null ? Number(r.latency_ms).toFixed(1) + ' ms' : '\u2014';
  const body = html`<div class="tr-meta mono">
      <span>${tt('router', 'router')} ${r.backend || 'heuristic'}</span>
      ${r.model ? html`<span>${r.model}</span>` : null}
      ${r.route ? html`<span>${tt('route', 'route')} ${r.route}</span>` : null}
      ${r.specialty ? html`<span>${tt('specialty', 'specialty')} ${r.specialty}</span>` : null}
      <span>${tt('confidence', 'confidence')} ${conf}</span>
      <span>${tt('latency', 'CPU latency')} ${lat}</span>
      ${r.fallback_reason ? html`<span>${tt('fallback', 'fallback')} ${r.fallback_reason}</span>` : null}
    </div>`;
  if (compact) return html`<div class="tr-routing-line">${body}</div>`;
  return html`
    <section class="tr-card tr-routing" aria-label=${tt('routing', 'Semantic routing')}>
      <h4>${tt('routing', 'Semantic routing')}</h4>
      ${body}
    </section>`;
}

function thinkingPolicyLine(tp) {
  if (!tp || typeof tp !== 'object') return null;
  const req = tp.requested_level || 'default';
  const eff = tp.effective_level || req;
  return html`<div class="tr-meta mono">
      ${tp.wp_id ? html`<span class="tr-tp-wp">${tp.wp_id}</span>` : null}
      <span>${tt('thinking_requested', 'requested')}: ${req}</span>
      <span>${tt('thinking_effective', 'effective')}: <b>${eff}</b></span>
      ${tp.max_thinking_level ? html`<span>${tt('thinking_max', 'max')}: ${tp.max_thinking_level}</span>` : null}
      ${tp.clamped ? html`<span class="tr-badge tr-tp-clamped">${tt('thinking_clamped', 'clamped')}</span>` : null}
      <span>${tp.allow_override === false ? tt('thinking_override_off', 'override: off') : tt('thinking_override_on', 'override: on')}</span>
      ${tp.source ? html`<span>${tt('thinking_source', 'source')}: ${tp.source}</span>` : null}
    </div>
    ${tp.reason ? html`<div class="tr-tp-reason small-text">${tp.reason}</div>` : null}
    ${tp.directive ? html`<div class="tr-tp-directive small-text muted">${tt('thinking_directive', 'directive')}: ${tp.directive}</div>` : null}`;
}

function thinkingPolicyCard(r, compact) {
  if (!r || typeof r !== 'object') return null;
  const tp = r.thinking_policy && typeof r.thinking_policy === 'object' && Object.keys(r.thinking_policy).length
    ? r.thinking_policy : null;
  const decisions = Array.isArray(r.thinking_decisions) ? r.thinking_decisions.filter((d) => d && typeof d === 'object') : [];
  if (!tp && !decisions.length) return null;
  if (compact) {
    return html`<div class="tr-routing-line tr-thinking-line">${tp ? thinkingPolicyLine(tp) : null}</div>`;
  }
  return html`
    <section class="tr-card tr-thinking-policy" id="traceThinkingPolicy" aria-label=${tt('thinking_policy', 'Thinking policy')}>
      <h4>${tt('thinking_policy', 'Thinking policy')}</h4>
      ${tp ? thinkingPolicyLine(tp) : null}
      ${decisions.length ? html`
        <div class="tr-tp-decisions">
          <div class="muted small-text">${tt('thinking_decisions', 'Work-package thinking decisions')} (${decisions.length})</div>
          <ul class="tr-list tr-tp-list">
            ${decisions.map((d, i) => html`<li key=${i}>${thinkingPolicyLine(d)}</li>`)}
          </ul>
        </div>` : null}
    </section>`;
}

// WP-9801: the run's execution loop. The `loop_selected` event Part A records
// carries mode / rationale / override_applied; the trace payload exposes it as
// a `loop` block (and Slice 2A may surface `selected_loop` + `loop_rationale`
// directly). Every shape is read gracefully and nothing throws on absence.
function loopInfo(d) {
  if (!d || typeof d !== 'object') return null;
  let loop = (d.loop && typeof d.loop === 'object') ? d.loop
    : (d.loop_selected && typeof d.loop_selected === 'object') ? d.loop_selected
    : null;
  if (!loop) {
    const mode = d.selected_loop || d.loop_mode || d.execution_mode;
    if (!mode) return null;
    loop = { mode: mode, rationale: d.loop_rationale || d.loop_reason || d.reason || '',
             override_applied: d.loop_override_applied || d.override_applied,
             fallback_from: d.loop_fallback_from };
  }
  const mode = String(loop.mode || loop.selected_loop || '').trim();
  if (!mode) return null;
  return {
    mode: mode,
    rationale: String(loop.rationale || loop.reason || '').trim(),
    override: !!(loop.override_applied
      || (loop.rationale && String(loop.rationale).indexOf('explicit override') === 0)),
    fallback: String(loop.fallback_from || '').trim(),
  };
}

function loopCard(info) {
  if (!info) return null;
  const tip = info.rationale
    ? tt('loop_reason', 'Execution loop: {mode} \u2014 {reason}', { mode: info.mode, reason: info.rationale })
    : tt('loop_title', 'Execution loop: {mode}', { mode: info.mode });
  return html`
    <section class="tr-card tr-loop" id="traceLoopCard" aria-label=${tt('loop', 'Execution loop')}>
      <h4>${tt('loop', 'Execution loop')}</h4>
      <div class="tr-meta mono">
        <span class="tr-badge tr-loop-pill" title=${tip}>${tt('loop_pill', 'Loop')}: ${info.mode}</span>
        ${info.override ? html`<span class="tr-badge">${tt('loop_override', 'manual override')}</span>` : null}
        ${info.fallback ? html`<span class="muted small-text">${tt('loop_fallback', 'unknown {from} fell back to two_phase', { from: info.fallback })}</span>` : null}
        ${info.rationale ? html`<span class="muted small-text">${tt('loop_why', 'why')}: ${info.rationale}</span>` : null}
      </div>
    </section>`;
}

function spanDetail(span) {
  const text = payloadText(span.payload);
  const routed = span.payload && (span.payload.routing || span.payload.router);
  const tpWrap = span.payload && span.payload.thinking_policy ? { thinking_policy: span.payload.thinking_policy } : null;
  return html`
    <div class="tr-detail">
      ${span.summary ? html`<div class="tr-summary">${span.summary}</div>` : null}
      ${routingCard(routed, true)}
      ${thinkingPolicyCard(tpWrap, true)}
      <div class="tr-meta mono">
        <span>${tt('span_id', 'span')} ${short(span.span_id, 16)}</span>
        ${span.turn_index != null ? html`<span>${tt('turn', 'turn')} ${span.turn_index}</span>` : null}
        ${span.tokens_in != null || span.tokens_out != null ? html`<span>${tt('tokens', 'tokens')} ${fmtN(span.tokens_in)} in / ${fmtN(span.tokens_out)} out</span>` : null}
        ${span.cache_read_tokens != null ? html`<span>${tt('cache_read', 'cache read')} ${fmtN(span.cache_read_tokens)}</span>` : null}
        ${span.prefix_hash ? html`<span title=${span.prefix_hash}>#${short(span.prefix_hash)}</span>` : null}
        ${span.prefix_boundary_idx != null ? html`<span>${tt('kv_boundary', 'KV prefix ends at message')} ${span.prefix_boundary_idx}</span>` : null}
      </div>
      ${text ? html`<pre class="tr-payload" tabindex="0" aria-label=${tt('payload', 'Payload')}>${text}</pre>`
        : html`<div class="tip">${tt('no_payload', 'No payload recorded for this span.')}</div>`}
    </div>`;
}

function renderSpan(span, depth, ctx) {
  const t = ctx.t;
  const id = span.span_id;
  const kids = ctx.kids.get(id) || [];
  const hasKids = kids.length > 0;
  const folded = t.collapsed.has(id);
  const open = t.open.has(id);
  const start = num(span.start_ms);
  const dur = num(span.duration_ms);
  const left = Math.min(100, (start / ctx.total) * 100);
  const width = Math.min(100 - left, Math.max(0.5, (dur / ctx.total) * 100));
  const kindName = tt('kind.' + span.kind, KIND_NAMES[span.kind] || span.kind || 'span');
  const name = span.name || kindName;
  const tokens = span.tokens_in != null || span.tokens_out != null
    ? fmtN(span.tokens_in) + ' in / ' + fmtN(span.tokens_out) + ' out' : '';
  return html`
    <li key=${id} class=${'tr-node tr-kind-' + (span.kind || 'other')}>
      <div class="tr-row" style=${'padding-left:' + (depth * 16 + 4) + 'px'}>
        ${hasKids ? html`<button class="tr-toggle" aria-expanded=${folded ? 'false' : 'true'}
            aria-label=${(folded ? tt('expand', 'Expand') : tt('collapse', 'Collapse')) + ': ' + name}
            onClick=${() => toggle(t.collapsed, id)}>${folded ? '\u25B8' : '\u25BE'}</button>`
          : html`<span class="tr-toggle-gap" aria-hidden="true"></span>`}
        <button class="tr-title" aria-expanded=${open ? 'true' : 'false'}
                title=${tt('details', 'Show details and payload')}
                onClick=${() => toggle(t.open, id)}>
          <span class="tr-kind">${kindName}</span>
          <span class="tr-name">${name}</span>
        </button>
        ${statusBadge(span.status)}
        ${span.payload && span.payload.thinking_policy ? html`<span class=${'tr-badge' + (span.payload.thinking_policy.clamped ? ' tr-tp-clamped' : '')}>${span.payload.thinking_policy.effective_level || 'default'}${span.payload.thinking_policy.clamped ? ' (' + tt('thinking_clamped', 'clamped') + ')' : ''}</span>` : null}
        ${span.prefix_boundary_idx != null ? html`<span class="tr-badge tr-kvb" title=${tt('kv_boundary', 'KV prefix ends at message')}>KV @${span.prefix_boundary_idx}</span>` : null}
        <span class="tr-timing mono" title=${tt('timing', 'start \u00B7 duration')}>${fmtMs(start)} \u00B7 ${fmtMs(dur)}</span>
        ${tokens ? html`<span class="tr-tok mono">${tokens}</span>` : null}
        <span class="tr-bar" aria-hidden="true"><span class="tr-fill" style=${'left:' + left + '%;width:' + width + '%'}></span></span>
      </div>
      ${open ? spanDetail(span) : null}
      ${hasKids && !folded ? html`<ul class="tr-children">${kids.map((k) => renderSpan(k, depth + 1, ctx))}</ul>` : null}
    </li>`;
}

function incompleteBanner(d) {
  if (!d) return null;
  const malformed = num(d.malformed_count != null ? d.malformed_count : d.malformed_records);
  const truncated = num(d.truncated_count != null ? d.truncated_count : d.truncated_records);
  const incomplete = !!(d.incomplete || malformed || truncated);
  if (!incomplete) return null;
  const bits = [];
  if (malformed) bits.push(malformed + ' ' + tt('malformed_records', 'malformed/truncated JSONL record(s)'));
  if (truncated) bits.push(truncated + ' ' + tt('truncated_records', 'truncated at the log tail'));
  return html`
    <div id="traceIncomplete" class="note-box trace-incomplete" role="alert"
         data-malformed-count=${malformed} data-truncated-count=${truncated}>
      <b>${tt('incomplete_title', 'Incomplete trace data')}</b>
      <span>${tt('incomplete_detail', 'Some event-log records could not be parsed and were skipped (not silently dropped); the valid spans below are still shown.')}${bits.length ? ' ' + bits.join(' · ') : ''}</span>
    </div>`;
}

function runSummary(d) {
  const hit = d.kv_cache_hit_pct != null ? Number(d.kv_cache_hit_pct).toFixed(1) + '%' : '\u2014';
  const prefix = d.prefix_hash || d.prefix_boundary_idx != null;
  return html`
    <div class="tr-summary-bar">
      <span class="tr-model mono">${d.model || '\u2014'}</span>
      ${d.provider ? html`<span class="tag">${d.provider}</span>` : null}
      <span class="muted small-text">${fmtStarted(d.started_at)}</span>
      <span class="grow"></span>
      <span class="tr-stat"><span class="muted">${tt('total', 'total')}</span> <b class="mono">${fmtMs(d.total_duration_ms)}</b></span>
      <span class="tr-stat"><span class="muted">${tt('kv_hit', 'KV hit')}</span> <b class="mono">${hit}</b></span>
      ${prefix ? html`<span class="tr-badge tr-kvb" title=${d.prefix_hash || ''}>${tt('kv_prefix', 'KV prefix')}${d.prefix_boundary_idx != null ? ' \u00B7 msg ' + d.prefix_boundary_idx : ''}${d.prefix_hash ? ' \u00B7 #' + short(d.prefix_hash) : ''}</span>` : null}
    </div>`;
}

const autopsyLabel = (code, fallback) =>
  PDC.t('autopsy.category.' + code, null, fallback || String(code || '').replace(/_/g, ' '));
const nextLabel = (code) => PDC.t('autopsy.next.' + code, null, label(code));
const classLabel = (fc) => PDC.t('diag.class.' + fc, null, String(fc || '').replace(/_/g, ' '));

// WP-9805A: the shared structured diagnostic record, when the trace payload
// carries one (Slice 8A). Read tolerantly; the plain autopsy verdict below
// stays authoritative when no structured record is present.
function diagnosticCard(d) {
  const rec = d && (d.diagnostic || d.diagnostic_record)
    && typeof (d.diagnostic || d.diagnostic_record) === 'object'
    ? (d.diagnostic || d.diagnostic_record) : null;
  if (!rec) return null;
  const fc = String(rec.failure_class || rec.failure_category || rec.category || '').trim();
  const facts = Array.isArray(rec.observed_facts || rec.facts) ? (rec.observed_facts || rec.facts) : [];
  const nextCheck = typeof rec.next_check === 'object' && rec.next_check
    ? label(rec.next_check) : (rec.next_check || rec.next_safe_check || '');
  return html`
    <section class="tr-card tr-diagnostic" aria-label=${tt('diagnostic', 'Failure diagnosis')}>
      <h4>${tt('diagnostic', 'Failure diagnosis')}</h4>
      <div class="tr-meta mono">
        <span class="tr-badge">${tt('failure_class', 'failure class')}: <b>${fc ? classLabel(fc) : tt('class_unknown', 'unknown')}</b></span>
        ${rec.incomplete ? html`<span class="tr-badge tr-tp-clamped">${tt('log_incomplete', 'log incomplete')}</span>` : null}
      </div>
      ${facts.length ? html`<div class="muted small-text">${tt('observed_facts', 'Observed facts')}</div>
        <ul class="tr-list">${facts.slice(0, 6).map((f, i) => html`<li key=${i}>${label(f)}</li>`)}</ul>` : null}
      ${nextCheck ? html`<div class="small-text"><span class="muted">${tt('next_check', 'Next safe check')}:</span> ${label(nextCheck)}</div>` : null}
      <div class="tr-tools" style="margin-top:6px">
        <button class="small" onClick=${() => {
          if (PDC.openBugReport) PDC.openBugReport();
          else if (PDC.openDebugReport) PDC.openDebugReport(); // delegates to the gated modal
        }}>${tt('open_bug_report', 'Bug Report')}</button>
      </div>
    </section>`;
}

function autopsyCard(d) {
  if (!d.autopsy_category) return null;
  const cat = String(d.autopsy_category);
  const steps = Array.isArray(d.autopsy_next_steps) ? d.autopsy_next_steps : [];
  return html`
    <section class="tr-card tr-autopsy" aria-label=${tt('autopsy', 'Autopsy verdict')}>
      <h4>${tt('autopsy', 'Autopsy verdict')}</h4>
      <div class="tr-verdict"><b>${autopsyLabel(cat)}</b></div>
      ${steps.length ? html`<div class="muted small-text">${tt('next_steps', 'Next steps')}</div>
        <ol class="tr-steps">${steps.map((s, i) => html`<li key=${i}>${nextLabel(s)}</li>`)}</ol>` : null}
    </section>`;
}

function promptTable(rows) {
  if (!rows.length) return null;
  return html`
    <details class="tr-card" open>
      <summary>${tt('prompt_sections', 'Prompt sections')} <span class="muted">(${rows.length})</span></summary>
      <div class="tr-table-wrap">
        <table class="tr-table">
          <thead><tr>
            <th scope="col">#</th><th scope="col">${tt('section', 'section')}</th>
            <th scope="col">${tt('tokens', 'tokens')}</th><th scope="col">${tt('method', 'method')}</th>
            <th scope="col">${tt('state', 'state')}</th><th scope="col">${tt('hash', 'hash')}</th>
          </tr></thead>
          <tbody>${rows.map((s, i) => {
            const name = s.section || s.name || s.id || '#' + (i + 1);
            const tokens = s.tokens != null ? s.tokens : s.token_count;
            const state = s.disposition || s.state || '';
            const hash = s.content_hash || s.hash || s.sha256 || s.prefix_hash || '';
            const method = s.count_method || s.method || '';
            return html`<tr key=${i}>
              <td class="mono tr-num">${i + 1}</td>
              <td><span class="mono">${name}</span>${s.source ? html` <span class="tr-src">${s.source}</span>` : null}</td>
              <td class="mono tr-num">${fmtN(tokens)}</td>
              <td class="mono">${method || '\u2014'}</td>
              <td>${state ? html`<span class="tr-state">${state}</span>` : '\u2014'}</td>
              <td class="mono" title=${hash}>${short(hash)}</td>
            </tr>`;
          })}</tbody>
        </table>
      </div>
    </details>`;
}

function schemaList(items) {
  if (!items.length) return null;
  return html`
    <details class="tr-card">
      <summary>${tt('schema', 'Schema actions')} <span class="muted">(${items.length})</span></summary>
      <ul class="tr-list mono">${items.map((a, i) => html`<li key=${i}>${label(a)}</li>`)}</ul>
    </details>`;
}

// ------------------------------------------------------------ data + SSE ----
function traceRuns() {
  const sid = S.activeSessionId;
  return PDC.api('/api/trace/runs?limit=30').then((j) => {
    if (sid !== S.activeSessionId) return;
    if (j && j.ok) { S.trace.runs = Array.isArray(j.runs) ? j.runs : []; emit(); }
  }, () => {});
}

function traceLoad() {
  const t = S.trace;
  const sid = S.activeSessionId;
  const seq = ++t.seq;
  t.loading = true;
  emit();
  return PDC.api('/api/trace?run=' + encodeURIComponent(t.run || 'latest')).then((j) => {
    if (seq !== t.seq || sid !== S.activeSessionId) return;
    t.loading = false;
    if (j && j._status === 200 && j.ok && j.trace) {
      const tr = Object.assign({}, j.trace);
      tr.spans = Array.isArray(tr.spans) ? tr.spans.slice() : [];
      tr.debug_report_ready = j.debug_report_ready !== false;
      // W088: preserve the JSONL completeness diagnostics from either the
      // nested trace payload or the top-level envelope; never hide truncation.
      const malformed = Math.max(
        num(tr.malformed_count != null ? tr.malformed_count : tr.malformed_records),
        num(j.malformed_count != null ? j.malformed_count : j.malformed_records));
      const truncated = Math.max(
        num(tr.truncated_count != null ? tr.truncated_count : tr.truncated_records),
        num(j.truncated_count != null ? j.truncated_count : j.truncated_records));
      tr.malformed_count = malformed;
      tr.truncated_count = truncated;
      tr.malformed_records = malformed;
      tr.truncated_records = truncated;
      tr.total_lines = Math.max(num(tr.total_lines), num(j.total_lines));
      tr.incomplete = !!(tr.incomplete || j.incomplete || malformed || truncated);
      t.data = tr;
      t.error = '';
    } else {
      t.data = null;
      t.error = (j && j.detail) || tt('load_failed', 'The trace could not be loaded.');
    }
    emit();
  }, () => {
    if (seq !== t.seq) return;
    t.loading = false;
    t.error = tt('no_server', 'The GUI server did not answer.');
    emit();
  });
}

function traceRefresh() {
  traceRuns();
  traceLoad();
}

function scheduleReload() {
  const t = S.trace;
  clearTimeout(t.reloadTimer);
  t.reloadTimer = setTimeout(traceRefresh, 350);
}

// Event type -> the span kind it adds. Spans carrying a span_id merge into the
// row already shown (a later `call` can close an earlier one).
function traceEvent(type, ev) {
  const t = S.trace;
  if (!t.mounted) return;
  if (type === 'finish') { scheduleReload(); return; }
  if (type === 'loop_selected') {
    // WP-9801: the loop decision event — keep the live pill in sync until the
    // next full trace load reconciles it with the recorded event.
    t.loop = loopInfo(ev) || t.loop;
    emit();
    return;
  }
  const kind = LIVE_KIND[type];
  if (!kind) return;
  const d = t.data;
  if (!d) { scheduleReload(); return; }
  ev = ev || {};
  if (ev.run_id && d.run_id && ev.run_id !== d.run_id) return;
  if (t.run && d.run_id && d.run_id !== t.run) return;
  const spans = d.spans;
  const id = ev.span_id || 'live-' + type + '-' + (++t.liveSeq);
  const patch = {
    span_id: id,
    parent_id: ev.parent_id != null ? ev.parent_id : null,
    turn_index: ev.turn_index != null ? ev.turn_index : null,
    kind: kind,
    name: ev.name || ev.tool || (type === 'rate_limit_pause' ? 'rate limit pause' : kind),
    start_ms: ev.start_ms != null ? ev.start_ms : null,
    duration_ms: ev.duration_ms != null ? ev.duration_ms : null,
    tokens_in: ev.tokens_in != null ? ev.tokens_in : null,
    tokens_out: ev.tokens_out != null ? ev.tokens_out : null,
    cache_read_tokens: ev.cache_read_tokens != null ? ev.cache_read_tokens : null,
    prefix_hash: ev.prefix_hash || null,
    prefix_boundary_idx: ev.prefix_boundary_idx != null ? ev.prefix_boundary_idx : null,
    status: type === 'rate_limit_pause' ? 'paused'
      : (ev.status || (type === 'gate_error' ? 'error' : 'ok')),
    summary: ev.summary || '',
    payload: ev,
  };
  const span = spans.find((s) => s.span_id === id);
  if (span) {
    Object.keys(patch).forEach((k) => { if (patch[k] != null && patch[k] !== '') span[k] = patch[k]; });
    haystacks.delete(span);
  } else {
    if (patch.start_ms == null) {
      patch.start_ms = spans.reduce((m, s) => Math.max(m, num(s.start_ms) + num(s.duration_ms)), 0);
    }
    spans.push(patch);
  }
  emit();
}

// ------------------------------------------------------------------ view ----
function TraceView() {
  const t = S.trace;
  useEffect(() => {
    if (t.sid !== S.activeSessionId) {
      t.sid = S.activeSessionId;
      t.run = ''; t.runs = []; t.data = null; t.error = ''; t.loop = null;
      t.collapsed = new Set(); t.open = new Set();
    }
    t.mounted = true;
    traceRefresh();
    return () => { t.mounted = false; clearTimeout(t.reloadTimer); };
  }, [S.activeSessionId]);

  const d = t.data;
  const spans = d ? d.spans : [];
  const runs = t.runs || [];
  const tree = d ? buildTree(spans, t) : null;
  const total = d ? Math.max(1, num(d.total_duration_ms)
    || spans.reduce((m, s) => Math.max(m, num(s.start_ms) + num(s.duration_ms)), 0)) : 1;
  const ctx = { t: t, kids: tree ? tree.kids : new Map(), total: total };
  const promptRows = d && Array.isArray(d.prompt_sections) ? d.prompt_sections : [];
  const schema = d && Array.isArray(d.schema_actions) ? d.schema_actions : [];
  const debugReady = !(d && d.debug_report_ready === false);
  return html`
    <div class="tr-view" id="traceView">
      <div class="ws-tools tr-tools">
        <select class="tr-run" id="traceRun" aria-label=${tt('run_label', 'Run')}
                title=${tt('run_label', 'Run')} value=${t.run}
                onChange=${(e) => { t.run = e.target.value; t.collapsed = new Set(); t.open = new Set(); traceLoad(); }}>
          <option value="">${tt('run_last', 'Last run')}</option>
          ${runs.map((r) => html`<option key=${runId(r)} value=${runId(r)}>${runLabel(r)}</option>`)}
        </select>
        <button class="small" aria-label=${tt('refresh', 'Reload the trace')}
                title=${tt('refresh', 'Reload the trace')} disabled=${t.loading}
                onClick=${traceRefresh}>\u27F3</button>
        <button class="small ghost" id="tracePopoutBtn" type="button"
                aria-label=${PDC.t('gui.popout.trace', null, 'Pop out Execution Trace')}
                title=${PDC.t('gui.popout.trace', null, 'Pop out Execution Trace')}
                onClick=${() => PDC.popout('trace', tt('title', 'Execution Trace'))}>\u2B08</button>
        <span class="grow"></span>
        <button class="small" id="traceDiagnose" disabled=${!S.status.root}
                title=${tt('diagnose_title', 'why did this run fail? a structured, local-only diagnosis')}
                onClick=${() => { if (PDC.openDiagnosis) PDC.openDiagnosis(); }}>
          ${tt('diagnose', 'Why failed?')}</button>
        <button class="small" id="traceDebug" disabled=${!debugReady || !S.status.root}
                title=${tt('debug_title', 'a redacted, shareable report you copy or save yourself; nothing is sent')}
                onClick=${() => {
                  // WP-9805A audit: every Debug Report entry point goes
                  // through the gated modal (post-edit redaction recheck,
                  // consent-gated hosted assist); the openDebugReport alias
                  // delegates to the same gated modal.
                  if (PDC.openBugReport) PDC.openBugReport();
                  else if (PDC.openDebugReport) PDC.openDebugReport();
                }}>${tt('debug_report', 'Debug Report')}</button>
      </div>
      <div class="tr-filters">
        <input type="search" class="tr-search" id="traceSearch" spellcheck="false" autocomplete="off"
               placeholder=${tt('search_ph', 'Search spans, payloads, hashes\u2026')}
               aria-label=${tt('search_label', 'Search the trace')} value=${t.q}
               onInput=${(e) => { t.q = e.target.value; emit(); }} />
        <div class="tr-chips" role="group" aria-label=${tt('filter_label', 'Filter by kind')}>
          ${KINDS.map((k) => html`<button key=${k} class=${'tr-chip' + (t.kind === k ? ' on' : '')}
              aria-pressed=${t.kind === k ? 'true' : 'false'}
              onClick=${() => { t.kind = k; emit(); }}>${tt('chip.' + k, KIND_NAMES[k])}</button>`)}
        </div>
      </div>
      <div class="tr-scroll">
        ${!d && t.loading ? html`<div class="tip">${tt('loading', 'Loading the trace\u2026')}</div>` : null}
        ${!d && !t.loading ? html`<div class=${t.error ? 'note-box err' : 'tip'}>${t.error || tt('empty', 'No run recorded yet. Run a Task or Auto job and its trace appears here live.')}</div>` : null}
        ${d ? html`
          ${incompleteBanner(d)}
          ${runSummary(d)}
          ${loopCard(loopInfo(d) || t.loop)}
          ${routingCard(d.routing)}
          ${thinkingPolicyCard(d.routing)}
          ${diagnosticCard(d)}
          ${autopsyCard(d)}
          ${promptTable(promptRows)}
          ${schemaList(schema)}
          <div class="tr-tree-head muted small-text">${PDC.fmtInt(tree.count)} / ${PDC.fmtInt(spans.length)} ${tt('spans', 'spans')}</div>
          ${!spans.length ? html`<div class="tip">${tt('no_spans', 'No spans recorded for this run yet.')}</div>`
            : !tree.roots.length ? html`<div class="tip">${tt('no_match', 'No span matches this filter.')}</div>`
            : html`<ul class="tr-tree" aria-label=${tt('tree_label', 'Execution spans')}>
                ${tree.roots.map((s) => renderSpan(s, 0, ctx))}
              </ul>`}
        ` : null}
      </div>
    </div>`;
}

PDC.TraceView = TraceView;
PDC.traceEvent = traceEvent;
PDC.traceRefresh = traceRefresh;

export { TraceView, traceEvent, traceRefresh };
