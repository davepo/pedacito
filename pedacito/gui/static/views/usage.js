// WP-9619 shared browser/desktop UsageReport projection.
// Pure formatters plus an accessible Preact detail/export panel.  The native
// desktop shell loads this same module through the loopback GUI origin.
import { html, useEffect, useState } from '../vendor.js';
import { PDC } from '../app.js';

const EVIDENCE_KEYS = {
  unknown: 'unknown', missing: 'unknown', unavailable: 'unknown',
  exact: 'confirmed', confirmed: 'confirmed',
  defensible_upper_bound: 'at_least', at_least: 'at_least',
  estimated: 'provisional', partial: 'provisional', provisional: 'provisional',
  usage_estimated: 'provisional', pending: 'pending',
  calculated: 'calculated', calculated_from_reported_usage: 'calculated',
  reported: 'reported', provider_reported: 'reported',
  provider_corrected: 'provider_corrected', 'provider-corrected': 'provider_corrected',
  invoice_matched: 'invoice_matched', 'invoice-matched': 'invoice_matched',
  flat_rate: 'flat_rate', 'flat-rate': 'flat_rate', token_plan: 'flat_rate',
  subscription: 'flat_rate', flat_rate_quota: 'flat_rate',
  local: 'local', local_gpu: 'local',
  confirmed_zero: 'confirmed_zero', 'confirmed zero': 'confirmed_zero',
  legacy_unverified: 'legacy_unverified', legacy_journal_unverified: 'legacy_unverified',
  'legacy/unverified': 'legacy_unverified',
};

const EVIDENCE_TEXT = {
  unknown: 'unknown', at_least: 'at least', provisional: 'provisional',
  pending: 'pending', calculated: 'calculated', reported: 'reported',
  provider_corrected: 'provider-corrected',
  invoice_matched: 'invoice-matched', flat_rate: 'flat-rate', local: 'local',
  confirmed_zero: 'confirmed zero', confirmed: 'confirmed',
  legacy_unverified: 'legacy/unverified',
};

function tt(key, fallback, vars) {
  return PDC.t('gui.usage.' + key, vars || null, fallback);
}

function canonicalEvidenceKey(value) {
  const raw = String(value == null || value === '' ? 'unknown' : value).toLowerCase();
  return EVIDENCE_KEYS[raw] || 'unknown';
}

function evidenceLabel(value) {
  const key = canonicalEvidenceKey(value);
  const fallback = EVIDENCE_TEXT[key] || 'unknown';
  return PDC.t('usage.evidence.' + key, null, fallback);
}

function numberOrUnknown(value) {
  return value == null || value === '' ? evidenceLabel('unknown') : PDC.fmtInt(Number(value) || 0);
}

function countValue(value) {
  return Array.isArray(value) ? value.length : value;
}

function moneyMicro(value) {
  if (value == null || value === '') return evidenceLabel('unknown');
  try {
    const amount = BigInt(String(value));
    const negative = amount < 0n;
    const absolute = negative ? -amount : amount;
    const whole = absolute / 1000000n;
    const fraction = String(absolute % 1000000n).padStart(6, '0');
    return (negative ? '-$' : '$') + whole.toString() + '.' + fraction;
  } catch (e) {
    return evidenceLabel('unknown');
  }
}

function normalizeUsage(input) {
  let report = input || null;
  if (report && report.report && typeof report.report === 'object') report = report.report;
  if (report && !report.summary && report.usage_evidence) report = report.usage_evidence;
  if (!report || typeof report !== 'object') return null;
  // Campaign cockpit's compact shared-evidence shape.
  if (!report.summary && report.money_evidence) {
    const money = report.money_evidence || {};
    report = {
      ...report,
      identity: {
        ledger_revision: report.ledger_revision,
        freshness: report.freshness,
        query: { scope: 'campaign' },
      },
      summary: {
        known_cost: money.known_cost,
        pending_maximum_liability: money.pending_maximum_liability,
        missing_receipts: money.missing_receipts,
        flat_rate_quota: money.flat_rate_quota,
        local_usage: money.local_usage,
        cumulative: null,
        context: null,
        provisional: null,
        protected_allocations: {},
      },
      detail: {
        corrections: report.corrections,
        unique_attempt_rows: report.unique_attempt_rows,
        own: report.own,
        inclusive: report.inclusive,
        unattributed: report.unattributed,
        attempts: [],
        adjustments: [],
        rollups: {},
      },
    };
  }
  return report;
}

function sourceLabel(source) {
  return evidenceLabel(canonicalEvidenceKey(source));
}

function knownCost(report) {
  const r = normalizeUsage(report);
  const known = r && r.summary && r.summary.known_cost;
  if (!known || known.amount_micro_usd == null) return evidenceLabel('unknown');
  const coverage = r.coverage || {};
  const incomplete = !!(Number(coverage.missing || 0) || Number(coverage.partial || 0)
    || r.legacy_incomplete || r.evidence_source === 'legacy_journal_incomplete');
  const micro = known.amount_micro_usd;
  const settled = Number(known.settled_attempts || 0);
  const complete = Number(coverage.complete || 0);
  if (Number(micro) === 0 && settled === 0) return evidenceLabel('unknown');
  if (Number(micro) === 0 && settled > 0 && complete > 0 && !incomplete) {
    return moneyMicro(0) + ' [' + evidenceLabel('confirmed_zero') + ']';
  }
  const prefix = incomplete || !complete ? evidenceLabel('at_least') + ' ' : '';
  return prefix + moneyMicro(micro) + ' [' + sourceLabel(known.source) + ']';
}

function pendingCost(report) {
  const r = normalizeUsage(report);
  const pending = r && r.summary && r.summary.pending_maximum_liability;
  if (!pending || pending.amount_micro_usd == null) {
    return evidenceLabel('unknown') + ' [' + evidenceLabel('pending') + ']';
  }
  const coverage = r.coverage || {};
  const unresolved = Number(coverage.missing || 0) || Number(coverage.partial || 0)
    || Number((r.summary.provisional || {}).partial_usage_attempts || 0);
  if (Number(pending.amount_micro_usd) === 0 && (unresolved
      || !Number((r.coverage || {}).dispatched_attempts || 0))) {
    return evidenceLabel('unknown') + ' [' + evidenceLabel('pending') + ']';
  }
  if (Number(pending.amount_micro_usd) === 0) {
    return moneyMicro(0) + ' [' + evidenceLabel('confirmed_zero') + ']';
  }
  return moneyMicro(pending.amount_micro_usd) + ' [' + evidenceLabel('pending') + ']';
}

function tokenText(value, evidence) {
  if (value == null) return evidenceLabel('unknown');
  const key = canonicalEvidenceKey(evidence);
  const label = evidenceLabel(key);
  if (Number(value) === 0 && key === 'confirmed') {
    return numberOrUnknown(value) + ' [' + evidenceLabel('confirmed_zero') + ']';
  }
  if (['unknown', 'legacy_unverified', 'provisional', 'at_least'].includes(key)) {
    return evidenceLabel('at_least') + ' ' + numberOrUnknown(value) + ' [' + label + ']';
  }
  return numberOrUnknown(value) + ' [' + label + ']';
}

function headroomText(report) {
  const r = normalizeUsage(report);
  const headroom = r && r.headroom;
  if (!headroom) return evidenceLabel('unknown');
  const status = String(headroom.status || 'unknown');
  if (headroom.amount_micro_usd == null) {
    return status + ' [' + evidenceLabel('unknown') + ']';
  }
  if (Number(headroom.amount_micro_usd) === 0 && headroom.guarantee) {
    return status + ' ' + moneyMicro(0) + ' [' + evidenceLabel('confirmed_zero') + ']';
  }
  const label = headroom.guarantee ? evidenceLabel('confirmed') : evidenceLabel('provisional');
  return status + ' ' + moneyMicro(headroom.amount_micro_usd) + ' [' + label + ']';
}

function protectedText(report) {
  const r = normalizeUsage(report) || {};
  const summary = r.summary || {};
  const headroom = r.headroom || {};
  let protectedRows = summary.protected_allocations;
  if ((!protectedRows || !Object.keys(protectedRows).length) && headroom.protected_allocations) {
    protectedRows = headroom.protected_allocations.categories || headroom.protected_allocations;
  }
  if (!protectedRows || typeof protectedRows !== 'object' || !Object.keys(protectedRows).length) {
    return evidenceLabel('unknown');
  }
  return Object.entries(protectedRows).map(([name, value]) => {
    const remaining = value && typeof value === 'object' ? value.remaining_usd : value;
    const amount = remaining == null ? evidenceLabel('unknown') : '$' + Number(remaining).toFixed(6);
    const protectedLabel = !value || typeof value !== 'object' || value.protected !== false
      ? evidenceLabel('confirmed') : evidenceLabel('unknown');
    return name + ': ' + amount + ' [' + protectedLabel + ']';
  }).join(' · ');
}

function rollupMoney(value, row, pending) {
  const data = row || {};
  if (value == null) return evidenceLabel('unknown');
  const incomplete = Number(data.missing || 0) || Number(data.partial || 0);
  const attempts = Number(data.attempts || 0);
  const complete = Number(data.complete || 0);
  if (Number(value) === 0 && (!attempts || (pending && incomplete))) {
    return evidenceLabel('unknown') + (pending ? ' [' + evidenceLabel('pending') + ']' : '');
  }
  if (Number(value) === 0 && !pending && complete > 0 && !incomplete) {
    return moneyMicro(0) + ' [' + evidenceLabel('confirmed_zero') + ']';
  }
  if (Number(value) === 0 && !pending && incomplete) {
    return evidenceLabel('at_least') + ' ' + moneyMicro(0) + ' ['
      + evidenceLabel('provisional') + ']';
  }
  return moneyMicro(value) + (pending ? ' [' + evidenceLabel('pending') + ']' : '');
}

function summaryLines(input) {
  const r = normalizeUsage(input);
  if (!r) return [tt('empty', 'No usage evidence yet')];
  const identity = r.identity || {};
  const query = identity.query || {};
  const coverage = r.coverage || {};
  const summary = r.summary || {};
  const detail = r.detail || {};
  const cumulative = summary.cumulative || {};
  const context = summary.context || {};
  const flat = summary.flat_rate_quota || {};
  const local = summary.local_usage || {};
  const provisional = summary.provisional || {};
  const corrections = typeof detail.corrections === 'number'
    ? detail.corrections : (detail.adjustments || []).length;
  const comparison = r.statement_comparison;
  const lines = [
    tt('title', 'Usage evidence') + ': ' + String(r.contract || 'unknown')
      + ' · revision ' + numberOrUnknown(identity.ledger_revision)
      + ' · ' + String(identity.freshness || 'unknown')
      + ' · scope=' + String(query.scope || 'unknown')
      + ' · timezone=' + String(identity.timezone_reporting || query.timezone || 'UTC'),
    tt('coverage', 'Coverage') + ': dispatched=' + numberOrUnknown(coverage.dispatched_attempts)
      + ' complete=' + numberOrUnknown(coverage.complete)
      + ' partial=' + numberOrUnknown(coverage.partial)
      + ' missing=' + numberOrUnknown(coverage.missing)
      + ' unattributed=' + numberOrUnknown((detail.unattributed || []).length)
      + ' pre_dispatch_refusals_excluded=' + numberOrUnknown(coverage.pre_dispatch_refusals_excluded),
    PDC.t('cli.usage.context', null, 'Context occupancy') + ': '
      + tokenText(context.occupancy_tokens, context.occupancy_evidence),
    PDC.t('cli.usage.cumulative', null, 'Cumulative tokens') + ': '
      + (summary.cumulative ? numberOrUnknown(cumulative.prompt_tokens) + ' in / '
        + numberOrUnknown(cumulative.completion_tokens) + ' out / '
        + numberOrUnknown(cumulative.cached_tokens) + ' cached / '
        + numberOrUnknown(cumulative.cache_write_tokens) + ' cache-write ['
        + evidenceLabel(cumulative.evidence) + ']' : evidenceLabel('unknown')),
    PDC.t('cli.usage.cost', null, 'Known cost') + ': ' + knownCost(r),
    PDC.t('cli.usage.pending', null, 'Pending maximum liability') + ': ' + pendingCost(r),
    PDC.t('cli.usage.missing_receipts', null, 'Missing receipts') + ': '
      + numberOrUnknown(summary.missing_receipts),
    PDC.t('cli.usage.provisional', null, 'Provisional') + ': '
      + numberOrUnknown(provisional.partial_usage_attempts) + ' [' + evidenceLabel('provisional') + ']',
    PDC.t('cli.usage.flat_rate', null, 'Flat-rate quota') + ': '
      + numberOrUnknown(flat.calls) + ' calls / ' + numberOrUnknown(flat.tokens)
      + ' tokens [' + evidenceLabel('flat_rate') + ']',
    PDC.t('cli.usage.local', null, 'Local usage') + ': '
      + numberOrUnknown(local.calls) + ' calls / '
      + (local.seconds == null ? evidenceLabel('unknown') : Number(local.seconds).toFixed(1) + 's')
      + ' [' + evidenceLabel('local') + ']',
    tt('corrections', 'Corrections') + ': ' + numberOrUnknown(corrections),
    'Own: attempts=' + numberOrUnknown((detail.own || {}).attempts)
      + ' settled=' + rollupMoney((detail.own || {}).settled_micro_usd, {
        attempts: (detail.own || {}).attempts,
        complete: coverage.complete,
        partial: coverage.partial,
        missing: coverage.missing,
      }, false)
      + ' · Inclusive: attempts=' + numberOrUnknown((detail.inclusive || {}).attempts)
      + ' settled=' + rollupMoney((detail.inclusive || {}).settled_micro_usd, {
        attempts: (detail.inclusive || {}).attempts,
        complete: coverage.complete,
        partial: coverage.partial,
        missing: coverage.missing,
      }, false),
    tt('headroom', 'Headroom') + ': ' + headroomText(r),
    tt('protected', 'Protected allocations') + ': ' + protectedText(r),
    'Invoice-matched: ' + (comparison
      ? numberOrUnknown(countValue(comparison.matched)) + ' [' + evidenceLabel('invoice_matched') + ']'
        + ' · differing=' + numberOrUnknown(countValue(comparison.differing))
        + ' · unmatched=' + numberOrUnknown(countValue(comparison.unmatched_ledger))
        + ' · account-only=' + numberOrUnknown(countValue(comparison.account_only))
      : evidenceLabel('unknown') + ' [' + evidenceLabel('invoice_matched') + ']'),
  ];
  if (r.legacy_incomplete || r.evidence_source === 'legacy_journal_incomplete') {
    lines.push(evidenceLabel('legacy_unverified') + ': ' + (r.warnings || []).join(' · '));
  }
  (r.warnings || []).forEach((warning) => lines.push('warning: ' + warning));
  return lines;
}

function attemptCost(row) {
  const mode = String(row.billing_mode || '');
  if (['flat_rate_quota', 'token_plan', 'subscription'].includes(mode)) {
    return evidenceLabel('flat_rate');
  }
  if (mode === 'local_gpu') return evidenceLabel('local');
  const cost = row.cost || {};
  if (cost.actual_micro_usd != null) {
    const complete = row.usage_status === 'complete' && row.token_evidence === 'exact';
    if (Number(cost.actual_micro_usd) === 0 && complete) {
      return moneyMicro(0) + ' [' + evidenceLabel('confirmed_zero') + ']';
    }
    return moneyMicro(cost.actual_micro_usd) + ' ['
      + sourceLabel(cost.amount_source || (row.money_evidence || {}).amount_source) + ']';
  }
  if (cost.retained_liability_micro_usd != null && Number(cost.retained_liability_micro_usd) > 0) {
    return moneyMicro(cost.retained_liability_micro_usd) + ' [' + evidenceLabel('pending') + ']';
  }
  return evidenceLabel('unknown');
}

function detailLines(input) {
  const r = normalizeUsage(input);
  if (!r) return [tt('empty', 'No usage evidence yet')];
  const detail = r.detail || {};
  const attempts = detail.attempts || [];
  const lines = [tt('attempts', 'Attempts') + ': ' + attempts.length];
  if (!attempts.length) lines.push(tt('empty', 'No usage evidence yet'));
  attempts.forEach((row) => {
    const tokens = row.tokens || {};
    lines.push('  - ' + String(row.entry_id || row.attempt_id || 'unknown')
      + ' attempt=' + String(row.attempt_id || 'unknown')
      + ' session=' + String(row.session_id || 'unknown')
      + ' root=' + String(row.root_task_id || 'unknown')
      + ' parent=' + String(row.parent_task_id || 'unknown')
      + ' role=' + String(row.role || 'unknown')
      + ' status=' + String(row.status || 'unknown')
      + ' tokens=' + numberOrUnknown(tokens.prompt) + '/' + numberOrUnknown(tokens.completion)
      + ' [' + evidenceLabel(row.token_evidence) + ']'
      + ' cost=' + attemptCost(row)
      + ' missing_components=' + ((row.missing_usage_components || []).join(',') || '0')
      + ' corrections=' + (row.corrections || []).length);
  });
  const rollups = detail.rollups || {};
  ['by_session', 'by_root'].forEach((key) => {
    const buckets = rollups[key] || {};
    lines.push(key + ':');
    const names = Object.keys(buckets);
    if (!names.length) lines.push('  ' + evidenceLabel('unknown'));
    names.sort().forEach((name) => {
      const row = buckets[name] || {};
      lines.push('  ' + name + ': attempts=' + numberOrUnknown(row.attempts)
        + ' complete=' + numberOrUnknown(row.complete)
        + ' partial=' + numberOrUnknown(row.partial)
        + ' missing=' + numberOrUnknown(row.missing)
        + ' settled=' + rollupMoney(row.settled_micro_usd, row, false)
        + ' pending=' + rollupMoney(row.retained_liability_micro_usd, row, true));
    });
  });
  lines.push('Evidence labels: ' + [
    'unknown', 'at_least', 'provisional', 'pending', 'calculated', 'reported',
    'provider_corrected', 'invoice_matched', 'flat_rate', 'local',
    'confirmed_zero', 'confirmed', 'legacy_unverified',
  ].map(evidenceLabel).join(' · '));
  return lines;
}

function usageCostText(status) {
  const s = status || {};
  if (s.usage_evidence) return knownCost(s.usage_evidence);
  return s.session_cost_display || evidenceLabel('unknown');
}

function usageFooterCostText(status) {
  const s = status || {};
  const report = normalizeUsage(s.usage_evidence);
  if (report) {
    const known = (report.summary || {}).known_cost || {};
    if (known.amount_micro_usd == null) return evidenceLabel('unknown');
    const micro = Number(known.amount_micro_usd);
    const settled = Number(known.settled_attempts || 0);
    if (micro === 0 && settled === 0) return evidenceLabel('unknown');
    const coverage = report.coverage || {};
    const incomplete = Number(coverage.missing || 0) || Number(coverage.partial || 0)
      || report.legacy_incomplete;
    return (incomplete ? '≥' : '') + '$' + (micro / 1000000).toFixed(4);
  }
  if (s.session_cost_usd == null) return evidenceLabel('unknown');
  const amount = Number(s.session_cost_usd);
  if (!Number.isFinite(amount)) return evidenceLabel('unknown');
  if (amount !== 0) return '$' + amount.toFixed(4);
  const key = canonicalEvidenceKey(s.cost_evidence || s.usage_cost_evidence);
  if (key === 'confirmed') return '$' + amount.toFixed(4);
  if (['provisional', 'at_least', 'pending'].includes(key)) return '$0.0000?';
  return evidenceLabel('unknown');
}

function usageDom(input, options) {
  const opts = options || {};
  const lines = summaryLines(input).concat(opts.detail ? detailLines(input) : []);
  return PDC.h('section', {
    class: 'usage-evidence' + (opts.compact ? ' compact' : ''),
    'aria-label': tt('title', 'Usage evidence'),
    'data-contract': String((normalizeUsage(input) || {}).contract || 'unknown'),
  }, lines.map((line, index) => PDC.h('div', {
    class: line.startsWith('warning:') ? 'usage-warning' : 'usage-line',
    role: line.startsWith('warning:') ? 'status' : null,
    text: line,
    key: index,
  })));
}

function downloadText(filename, content, format) {
  if (typeof document === 'undefined') return;
  const blob = new Blob([content], { type: format === 'csv' ? 'text/csv' : 'application/json' });
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement('a');
  anchor.href = url;
  anchor.download = filename;
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  setTimeout(() => URL.revokeObjectURL(url), 0);
}

function hasUsageSummary(report) {
  return !!(report && typeof report === 'object'
    && report.summary && typeof report.summary === 'object');
}

function reportSessionCheck(report, sessionId) {
  if (!report || !sessionId) return 'unknown';
  const query = (((report || {}).identity || {}).query) || {};
  const querySid = String(query.session_id || '').trim();
  if (querySid) return querySid === sessionId ? 'match' : 'mismatch';
  if (String(query.scope || '').trim().toLowerCase() === 'session') {
    const attempts = (((report || {}).detail || {}).attempts) || [];
    if (Array.isArray(attempts) && attempts.length) {
      const sids = attempts
        .map((row) => String((row || {}).session_id || '').trim())
        .filter(Boolean);
      if (sids.length) {
        return sids.every((sid) => sid === sessionId) ? 'match' : 'mismatch';
      }
    }
  }
  return 'unknown';
}

function resolveScope(propScope, propRootId, reportUsable, report) {
  const explicit = String(propScope || '').trim().toLowerCase();
  const query = (((reportUsable ? report : null) || {}).identity || {}).query || {};
  const reportScope = String(query.scope || '').trim().toLowerCase();
  const treeRequested = explicit === 'tree'
    || (explicit !== 'session' && reportScope === 'tree');
  if (!treeRequested) return { scope: 'session', rootId: '', query: 'scope=session' };
  let rootId = String(propRootId || '').trim();
  if (!rootId && explicit !== 'session' && reportScope === 'tree') {
    rootId = String(query.root_task_id || '').trim();
  }
  if (!rootId) return { scope: 'session', rootId: '', query: 'scope=session' };
  return {
    scope: 'tree',
    rootId,
    query: 'scope=tree&tree=' + encodeURIComponent(rootId),
  };
}

function UsageEvidence(props) {
  const sessionId = String(props.sessionId || '');
  const active = props.active !== false;
  const report = normalizeUsage(props.report);
  const reportQuery = (((report || {}).identity || {}).query) || {};
  const rawReportScope = String(reportQuery.scope || '').trim().toLowerCase();
  const reportCheck = reportSessionCheck(report, sessionId);
  const [open, setOpen] = useState(false);
  const [lifecycle] = useState(() => ({
    sessionId,
    propReport: props.report,
    propSessionId: sessionId,
    scopeQuery: undefined,
  }));
  const sessionChanged = lifecycle.sessionId !== sessionId;
  if (sessionChanged) {
    lifecycle.sessionId = sessionId;
    if (lifecycle.propReport !== props.report) {
      lifecycle.propReport = props.report;
      const explicitTree = String(props.scope || '').trim().toLowerCase() === 'tree'
        || rawReportScope === 'tree';
      lifecycle.propSessionId = (reportCheck === 'match'
        || (reportCheck === 'unknown' && explicitTree))
        ? sessionId : '';
    } else {
      lifecycle.propSessionId = '';
    }
  } else if (lifecycle.propReport !== props.report) {
    lifecycle.propReport = props.report;
    lifecycle.propSessionId = reportCheck === 'mismatch' ? '' : sessionId;
  }
  const propReportUsable = hasUsageSummary(report)
    && lifecycle.propSessionId === sessionId
    && reportCheck !== 'mismatch';
  const scopeInfo = resolveScope(props.scope, props.rootTaskId,
    propReportUsable, report);
  const scopeQuery = scopeInfo.query;
  const scopeChanged = lifecycle.scopeQuery !== undefined
    && lifecycle.scopeQuery !== scopeQuery;
  lifecycle.scopeQuery = scopeQuery;
  const willAutoLoad = active && !propReportUsable && !!sessionId;

  const [requestState] = useState(() => ({
    seq: 0,
    epoch: 0,
    inFlightKey: '',
    inFlightPromise: null,
    loadedKey: '',
    currentSessionId: sessionId,
  }));
  if (sessionChanged || scopeChanged) {
    requestState.epoch += 1;
    requestState.seq += 1;
    requestState.inFlightKey = '';
    requestState.inFlightPromise = null;
    requestState.loadedKey = '';
  }
  requestState.currentSessionId = sessionId;

  const [loaded, setLoaded] = useState(() => (
    propReportUsable && report && (report.detail || {}).attempts
      ? { sessionId, epoch: 0, report }
      : null
  ));
  const [loadingState, setLoadingState] = useState(() => (
    willAutoLoad ? { value: true, sessionId, epoch: 0 } : null
  ));
  const [errorState, setErrorState] = useState(null);
  const [effectState] = useState(() => ({
    sessionId: undefined,
    scopeQuery: undefined,
  }));

  const loadedReport = loaded && loaded.sessionId === sessionId
    && loaded.epoch === requestState.epoch ? loaded.report : null;
  const shown = loadedReport || (propReportUsable ? report : null);
  const shownReport = normalizeUsage(shown);
  const loading = !!(loadingState && loadingState.value
    && loadingState.sessionId === sessionId
    && loadingState.epoch === requestState.epoch);
  const errorMessage = errorState && errorState.sessionId === sessionId
    && errorState.epoch === requestState.epoch ? errorState.message : '';
  const pendingSwitchLoad = active && (sessionChanged || scopeChanged)
    && !propReportUsable && !!sessionId;
  const pendingAutoLoad = active && !propReportUsable && !!sessionId
    && !loadedReport && !loading && !errorMessage;
  const busy = loading || pendingSwitchLoad || pendingAutoLoad;
  // Native disabled drops focus to the body. Keep Refresh in the tab order
  // while loading so completion never has to guess whether to take focus back.
  const refresh = () => {
    if (!busy && sessionId) return load(true);
  };

  const setUnauthorized = () => {
    setErrorState({
      sessionId,
      epoch: requestState.epoch,
      message: tt('unauthorized', 'Not authorized for this session'),
    });
  };

  const load = (refresh) => {
    const reqSession = sessionId;
    if (!reqSession) {
      setUnauthorized();
      return Promise.resolve(null);
    }
    const reqQuery = scopeQuery;
    const reqEpoch = requestState.epoch;
    const refreshFlag = refresh ? '1' : '0';
    const key = reqSession + '|' + reqQuery + '|' + refreshFlag;
    if (!refresh && requestState.inFlightKey === key
        && requestState.inFlightPromise) {
      return requestState.inFlightPromise;
    }
    const seq = ++requestState.seq;
    requestState.inFlightKey = key;
    setLoadingState({ value: true, sessionId: reqSession, epoch: reqEpoch });
    setErrorState(null);
    const promise = PDC.api('/api/sessions/' + encodeURIComponent(reqSession)
      + '/usage?' + reqQuery + '&refresh=' + refreshFlag).then((j) => {
        if (requestState.currentSessionId !== reqSession
            || requestState.epoch !== reqEpoch
            || seq !== requestState.seq) return null;
        if (!j || !j.ok || !j.report) {
          throw new Error((j && j.detail) || tt('error', 'Usage evidence unavailable'));
        }
        requestState.loadedKey = reqSession + '|' + reqQuery + '|' + reqEpoch;
        setLoaded({ sessionId: reqSession, epoch: reqEpoch, report: j.report });
        return j.report;
      }).catch((e) => {
        if (requestState.currentSessionId !== reqSession
            || requestState.epoch !== reqEpoch
            || seq !== requestState.seq) return null;
        setErrorState({
          sessionId: reqSession,
          epoch: reqEpoch,
          message: String(e && e.message || e),
        });
        return null;
      }).finally(() => {
        if (requestState.inFlightKey === key) {
          requestState.inFlightKey = '';
          requestState.inFlightPromise = null;
        }
        if (requestState.currentSessionId === reqSession
            && requestState.epoch === reqEpoch
            && seq === requestState.seq) {
          setLoadingState(null);
        }
      });
    requestState.inFlightPromise = promise;
    return promise;
  };

  useEffect(() => {
    const first = effectState.sessionId === undefined
      && effectState.scopeQuery === undefined;
    const changed = !first && (effectState.sessionId !== sessionId
      || effectState.scopeQuery !== scopeQuery);
    effectState.sessionId = sessionId;
    effectState.scopeQuery = scopeQuery;
    if (changed) {
      requestState.epoch += 1;
      requestState.seq += 1;
      requestState.inFlightKey = '';
      requestState.inFlightPromise = null;
      requestState.loadedKey = '';
      setLoaded(null);
      setLoadingState(null);
      setErrorState(null);
    }
    return () => {
      requestState.epoch += 1;
      requestState.seq += 1;
      if (requestState.currentSessionId === sessionId) {
        requestState.inFlightKey = '';
        requestState.inFlightPromise = null;
      }
    };
  }, [sessionId, scopeQuery]);

  useEffect(() => {
    if (!active || propReportUsable) return;
    if (!sessionId) {
      setUnauthorized();
      return;
    }
    const autoKey = sessionId + '|' + scopeQuery + '|' + requestState.epoch;
    if (requestState.loadedKey === autoKey) return;
    if (requestState.inFlightKey === sessionId + '|' + scopeQuery + '|0') return;
    load(false);
  }, [active, sessionId, scopeQuery, propReportUsable]);

  const toggle = () => {
    const next = !open;
    setOpen(next);
    if (next && !loadedReport && !busy) load(false);
  };
  const exportReport = (format) => {
    const reqSession = sessionId;
    const reqQuery = scopeQuery;
    const reqEpoch = requestState.epoch;
    if (!reqSession) {
      setUnauthorized();
      return;
    }
    setErrorState(null);
    PDC.api('/api/sessions/' + encodeURIComponent(reqSession) + '/usage/export?format='
      + format + '&' + reqQuery + '&refresh=0').then((j) => {
        if (requestState.currentSessionId !== reqSession
            || requestState.epoch !== reqEpoch) return;
        if (!j || !j.ok || typeof j.content !== 'string') {
          throw new Error((j && j.detail) || tt('error', 'Usage evidence unavailable'));
        }
        downloadText(j.filename || ('usage-' + reqSession + '.' + format), j.content, format);
      }).catch((e) => {
        if (requestState.currentSessionId !== reqSession
            || requestState.epoch !== reqEpoch) return;
        setErrorState({
          sessionId: reqSession,
          epoch: reqEpoch,
          message: String(e && e.message || e),
        });
      });
  };

  const summaryText = (!hasUsageSummary(shownReport) && busy)
    ? [PDC.t('common.loading', null, 'Loading…')]
    : summaryLines(shownReport);
  const detailReady = !!(shownReport && (shownReport.detail || {}).attempts);
  return html`<section class=${'usage-evidence' + (props.compact ? ' compact' : '')}
    aria-label=${tt('title', 'Usage evidence')} data-contract=${(shownReport || {}).contract || 'unknown'}>
    <div class="usage-summary">${summaryText.map((line, i) => html`
      <div key=${i} class=${line.startsWith('warning:') ? 'usage-warning' : 'usage-line'}
        role=${line.startsWith('warning:') ? 'status' : null}>${line}</div>`)}</div>
    <div class="usage-actions" role="group" aria-label=${tt('detail', 'Detail')}>
      <button type="button" class="small" aria-expanded=${open ? 'true' : 'false'}
        aria-controls=${'usage-detail-' + (sessionId || 'campaign')} onClick=${toggle}>
        ${tt('detail', 'Detail')}</button>
      <button type="button" class="small" disabled=${!sessionId}
        aria-disabled=${busy ? 'true' : null} onClick=${refresh}>${tt('refresh', 'Refresh')}</button>
      <button type="button" class="small" disabled=${!sessionId}
        onClick=${() => exportReport('json')}>JSON</button>
      <button type="button" class="small" disabled=${!sessionId}
        onClick=${() => exportReport('csv')}>CSV</button>
    </div>
    ${errorMessage ? html`<div class="usage-error" role="alert">${errorMessage}</div>` : null}
    ${busy ? html`<div class="usage-loading" role="status">${PDC.t('common.loading', null, 'Loading…')}</div>` : null}
    ${open ? html`<div id=${'usage-detail-' + (sessionId || 'campaign')}
      class="usage-detail" tabIndex="0" role="region" aria-label=${tt('detail', 'Detail')}>
      ${detailReady ? detailLines(shown).map((line, i) => html`<div key=${i} class="usage-line">${line}</div>`)
        : (!busy && !errorMessage ? html`<div class="usage-line">${tt('empty', 'No usage evidence yet')}</div>` : null)}
    </div>` : null}
  </section>`;
}

export { UsageEvidence, attemptCost, canonicalEvidenceKey, detailLines, evidenceLabel,
  knownCost, moneyMicro, normalizeUsage, pendingCost, sourceLabel, summaryLines,
  tokenText, usageCostText, usageFooterCostText, usageDom };
