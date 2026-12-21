"""WP-9619 G6a C2 repair regression: UsageEvidence summary follows loaded report."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
USAGE_JS = ROOT / "pedacito/gui/static/views/usage.js"

POPULATED_REPORT = {
    "contract": "wp9619.usage-report.v1",
    "schema_version": 1,
    "identity": {
        "ledger_revision": 14,
        "freshness": "fresh",
        "query": {"scope": "session", "root_task_id": "camp_g6a_nested"},
        "timezone_reporting": "UTC",
    },
    "coverage": {
        "dispatched_attempts": 1,
        "complete": 1,
        "partial": 0,
        "missing": 0,
        "pre_dispatch_refusals_excluded": 0,
    },
    "summary": {
        "context": {"occupancy_tokens": None, "occupancy_evidence": "unknown"},
        "cumulative": {
            "prompt_tokens": 1000,
            "completion_tokens": 200,
            "cached_tokens": 400,
            "cache_write_tokens": 0,
            "evidence": "confirmed",
        },
        "known_cost": {
            "amount_micro_usd": 3000,
            "settled_attempts": 1,
            "source": "calculated_from_reported_usage",
        },
        "pending_maximum_liability": {"amount_micro_usd": 0},
        "missing_receipts": 0,
        "provisional": {"partial_usage_attempts": 0},
        "flat_rate_quota": {"calls": 0, "tokens": 0},
        "local_usage": {"calls": 0, "seconds": None},
        "protected_allocations": {},
    },
    "detail": {
        "corrections": 0,
        "unattributed": [],
        "attempts": [{
            "entry_id": "ent_r8_coord_1",
            "attempt_id": "att_r8_coord_1",
            "session_id": "ses_g6a_coord",
            "root_task_id": "camp_g6a_nested",
            "parent_task_id": "",
            "role": "coordinator",
            "status": "settled",
            "billing_mode": "metered_api",
            "usage_status": "complete",
            "token_evidence": "exact",
            "tokens": {"prompt": 1000, "completion": 200},
            "cost": {
                "actual_micro_usd": 3000,
                "amount_source": "calculated_from_reported_usage",
            },
            "missing_usage_components": [],
            "corrections": [],
        }],
        "adjustments": [],
        "rollups": {"by_session": {}, "by_root": {}},
    },
    "headroom": {
        "status": "uncapped",
        "amount_micro_usd": None,
        "protected_allocations": {},
    },
    "statement_comparison": {
        "matched": [],
        "differing": [],
        "unmatched_ledger": [],
        "account_only": [],
    },
    "warnings": [],
}

STALE_REPORT = {
    "contract": "wp9619.usage-report.v0",
    "schema_version": 1,
    "identity": {
        "ledger_revision": 3,
        "freshness": "stale",
        "query": {"scope": "session", "root_task_id": "camp_g6a_nested"},
        "timezone_reporting": "UTC",
    },
    "coverage": {
        "dispatched_attempts": 1,
        "complete": 1,
        "partial": 0,
        "missing": 0,
        "pre_dispatch_refusals_excluded": 0,
    },
    "summary": {
        "context": {"occupancy_tokens": None, "occupancy_evidence": "unknown"},
        "cumulative": None,
        "known_cost": {
            "amount_micro_usd": 1000,
            "settled_attempts": 1,
            "source": "calculated_from_reported_usage",
        },
        "pending_maximum_liability": {"amount_micro_usd": 0},
        "missing_receipts": 0,
        "provisional": {"partial_usage_attempts": 0},
        "flat_rate_quota": {"calls": 0, "tokens": 0},
        "local_usage": {"calls": 0, "seconds": None},
        "protected_allocations": {},
    },
    "detail": {
        "corrections": 0,
        "unattributed": [],
        "attempts": [],
        "adjustments": [],
        "rollups": {"by_session": {}, "by_root": {}},
    },
    "headroom": {"status": "uncapped", "amount_micro_usd": None,
                 "protected_allocations": {}},
    "statement_comparison": {
        "matched": [],
        "differing": [],
        "unmatched_ledger": [],
        "account_only": [],
    },
    "warnings": [],
}

RUNNER = r"""
const fs = require('fs');
const vm = require('vm');
const apiCalls = [];
const pendingRequests = [];
let nextResponse = null;
let responseMode = 'immediate';
let lastBlobParts = null;
let lastDownload = null;
const context = {
  console,
  PDC: {
    t: (key, vars, fallback) => fallback || key,
    fmtInt: (value) => Number(value || 0).toLocaleString('en-US'),
    h: (tag, props, ...children) => ({ tag, props, children }),
    api: (path) => {
      apiCalls.push(path);
      if (responseMode === 'defer') {
        return new Promise((resolve, reject) => {
          pendingRequests.push({ path, resolve, reject });
        });
      }
      return Promise.resolve(typeof nextResponse === 'function'
        ? nextResponse(path)
        : (nextResponse || { ok: false, detail: 'unexpected' }));
    },
  },
  Blob: function (parts) { lastBlobParts = Array.prototype.slice.call(parts); },
  URL: { createObjectURL: () => 'blob:test', revokeObjectURL: () => {} },
  document: {
    body: { appendChild: () => {} },
    createElement: () => {
      const anchor = {
        href: '', download: '',
        click: () => { lastDownload = { href: anchor.href, download: anchor.download }; },
        remove: () => {},
      };
      return anchor;
    },
  },
  setTimeout,
};
vm.createContext(context);
vm.runInContext(fs.readFileSync(process.argv[2], 'utf8'), context);
const Usage = context.Usage;
const populated = JSON.parse(fs.readFileSync(process.argv[3], 'utf8'));
const stale = JSON.parse(fs.readFileSync(process.argv[4], 'utf8'));

function clone(value) {
  return JSON.parse(JSON.stringify(value));
}

function resetApi(mode) {
  apiCalls.length = 0;
  pendingRequests.length = 0;
  responseMode = mode || 'immediate';
  nextResponse = null;
  lastBlobParts = null;
  lastDownload = null;
}

function sessionQueryFixtures(report, sid) {
  report.identity.query = {
    scope: 'session', root_task_id: 'camp_g6a_nested', session_id: sid,
  };
  const attempts = ((report.detail || {}).attempts) || [];
  attempts.forEach((row) => { row.session_id = sid; });
  return report;
}

function sessionFixture() {
  const report = clone(populated);
  report.identity.ledger_revision = 14;
  report.identity.freshness = 'fresh';
  sessionQueryFixtures(report, 'ses_g6a_coord');
  report.coverage = {
    dispatched_attempts: 1, complete: 1, partial: 0, missing: 0,
    pre_dispatch_refusals_excluded: 0,
  };
  report.summary.context = {
    occupancy_tokens: 2048, occupancy_evidence: 'confirmed',
  };
  report.summary.cumulative = {
    prompt_tokens: 1000, completion_tokens: 200, cached_tokens: 400,
    cache_write_tokens: 0, evidence: 'confirmed',
  };
  report.summary.known_cost = {
    amount_micro_usd: 3000, settled_attempts: 1,
    source: 'calculated_from_reported_usage',
  };
  report.summary.pending_maximum_liability = { amount_micro_usd: 0 };
  report.summary.missing_receipts = 0;
  report.summary.provisional = { partial_usage_attempts: 0 };
  report.summary.flat_rate_quota = { calls: 0, tokens: 0 };
  report.summary.local_usage = { calls: 0, seconds: 0 };
  report.summary.protected_allocations = {};
  report.headroom = {
    status: 'bounded', amount_micro_usd: 19230, enforcement: 'strict',
    guarantee: true, protected_allocations: {},
  };
  report.statement_comparison = null;
  report.warnings = [
    'missing receipts: headroom is net of retained maximum liability '
    + 'but final amounts may still rise',
  ];
  return report;
}

function sessionBReport() {
  const report = sessionFixture();
  report.identity.ledger_revision = 22;
  sessionQueryFixtures(report, 'ses_B');
  report.summary.known_cost.amount_micro_usd = 4000;
  report.summary.cumulative = {
    prompt_tokens: 2000, completion_tokens: 100, cached_tokens: 0,
    cache_write_tokens: 0, evidence: 'confirmed',
  };
  const attempt = report.detail.attempts[0];
  attempt.entry_id = 'ent_session_b';
  attempt.attempt_id = 'att_session_b';
  attempt.session_id = 'ses_B';
  attempt.tokens = { prompt: 2000, completion: 100 };
  attempt.cost.actual_micro_usd = 4000;
  return report;
}

function variantReport(revision, micro, entryId, sid) {
  const report = sessionFixture();
  report.identity.ledger_revision = revision;
  sessionQueryFixtures(report, sid || 'ses_g6a_coord');
  report.summary.known_cost.amount_micro_usd = micro;
  report.detail.attempts[0].entry_id = entryId;
  report.detail.attempts[0].attempt_id = 'att_' + entryId;
  report.detail.attempts[0].cost.actual_micro_usd = micro;
  return report;
}

function collectLines(tree) {
  const lines = [];
  function walk(value) {
    if (Array.isArray(value)) { value.forEach(walk); return; }
    if (!value || typeof value !== 'object') return;
    if (Array.isArray(value.strings) && Array.isArray(value.values)) {
      if (value.values.includes('usage-line') || value.values.includes('usage-warning')) {
        lines.push(String(value.values[value.values.length - 1]));
      }
      walk(value.values);
    }
  }
  walk(tree);
  return lines;
}

function collectText(value, out) {
  out = out || [];
  if (Array.isArray(value)) { value.forEach((item) => collectText(item, out)); return out; }
  if (typeof value === 'string') { out.push(value); return out; }
  if (!value || typeof value !== 'object') return out;
  if (Array.isArray(value.strings)) {
    value.strings.forEach((item) => out.push(item));
    value.values.forEach((item) => collectText(item, out));
  }
  return out;
}

function interpolatedAfter(node, marker) {
  for (let i = 0; i < node.strings.length; i++) {
    if (node.strings[i].includes(marker)) return node.values[i];
  }
  throw new Error('missing interpolation marker ' + marker);
}

function handlerFor(tree, label) {
  const values = tree.values;
  for (let i = 1; i < values.length; i++) {
    if (values[i] === label && typeof values[i - 1] === 'function') return values[i - 1];
  }
  throw new Error('missing handler for button ' + label);
}

function handlerForStatic(tree, label) {
  const stack = [tree];
  while (stack.length) {
    const value = stack.pop();
    if (Array.isArray(value)) { value.forEach((item) => stack.push(item)); continue; }
    if (!value || typeof value !== 'object') continue;
    if (Array.isArray(value.strings)) {
      for (let i = 1; i < value.strings.length; i++) {
        if (value.strings[i].includes('>' + label + '<')
            && typeof value.values[i - 1] === 'function') {
          return value.values[i - 1];
        }
      }
      value.values.forEach((item) => stack.push(item));
    }
  }
  throw new Error('missing static handler for button ' + label);
}

function expectLine(lines, needle) {
  if (!lines.some((line) => line.includes(needle))) {
    throw new Error('missing summary text ' + JSON.stringify(needle)
      + ' in:\n' + lines.join('\n'));
  }
}

function rejectLine(lines, needle) {
  if (lines.some((line) => line.includes(needle))) {
    throw new Error('unexpected text ' + JSON.stringify(needle)
      + ' in:\n' + lines.join('\n'));
  }
}

function expectNoTreeCalls() {
  if (apiCalls.some((path) => path.includes('scope=tree'))) {
    throw new Error('unexpected tree-scope request: ' + JSON.stringify(apiCalls));
  }
}

async function flush() {
  await new Promise((resolve) => setTimeout(resolve, 0));
  await Promise.resolve();
}

function assertLoaded(lines, tree) {
  if (lines.includes('No usage evidence yet')) {
    throw new Error('summary still empty after load:\n' + lines.join('\n'));
  }
  expectLine(lines, 'Usage evidence: wp9619.usage-report.v1 · revision 14'
    + ' · fresh · scope=session · timezone=UTC');
  expectLine(lines, 'Coverage: dispatched=1 complete=1 partial=0 missing=0');
  expectLine(lines, 'Known cost: $0.003000 [calculated]');
  expectLine(lines, 'Cumulative tokens: 1,000 in / 200 out / 400 cached'
    + ' / 0 cache-write [confirmed]');
  expectLine(lines, 'Headroom: uncapped [unknown]');
  if (interpolatedAfter(tree, 'data-contract=') !== 'wp9619.usage-report.v1') {
    throw new Error('stale data-contract: '
      + interpolatedAfter(tree, 'data-contract='));
  }
}

async function main() {
  // Headroom label parity with CLI/TUI for the session fixture.
  const session = sessionFixture();
  let sessionLines = Usage.summaryLines(session);
  expectLine(sessionLines, 'Headroom: bounded $0.019230 [confirmed]');
  rejectLine(sessionLines, 'Headroom: bounded $0.019230 [calculated]');
  expectLine(sessionLines, 'Known cost: $0.003000 [calculated]');
  expectLine(sessionLines, 'Pending maximum liability: $0.000000 [confirmed zero]');
  expectLine(sessionLines, 'Cumulative tokens: 1,000 in / 200 out / 400 cached'
    + ' / 0 cache-write [confirmed]');
  expectLine(sessionLines, 'Context occupancy: 2,048 [confirmed]');
  expectLine(sessionLines, 'Invoice-matched: unknown [invoice-matched]');

  const provisional = clone(session);
  provisional.headroom = {
    status: 'bounded', amount_micro_usd: 19230,
    guarantee: false, protected_allocations: {},
  };
  expectLine(Usage.summaryLines(provisional),
    'Headroom: bounded $0.019230 [provisional]');
  rejectLine(Usage.summaryLines(provisional),
    'Headroom: bounded $0.019230 [confirmed]');
  const zeroGuaranteed = clone(session);
  zeroGuaranteed.headroom = {
    status: 'bounded', amount_micro_usd: 0,
    guarantee: true, protected_allocations: {},
  };
  expectLine(Usage.summaryLines(zeroGuaranteed),
    'Headroom: bounded $0.000000 [confirmed zero]');
  const zeroProvisional = clone(session);
  zeroProvisional.headroom = {
    status: 'bounded', amount_micro_usd: 0,
    guarantee: false, protected_allocations: {},
  };
  expectLine(Usage.summaryLines(zeroProvisional),
    'Headroom: bounded $0.000000 [provisional]');
  rejectLine(Usage.summaryLines(zeroProvisional),
    'Headroom: bounded $0.000000 [confirmed zero]');

  // Initial null/{} report with a sessionId paints Loading… first (never a
  // false empty claim), auto-loads on mount, and issues no duplicate request.
  for (const initialReport of [null, {}]) {
    context.__resetHooks();
    resetApi('immediate');
    nextResponse = { ok: true, report: populated };
    const props = { report: initialReport, sessionId: 'ses_g6a_coord', compact: true };
    let tree = context.__render(Usage.UsageEvidence, props);
    if (interpolatedAfter(tree, 'data-contract=') !== 'unknown') {
      throw new Error('initial data-contract was not unknown');
    }
    const before = collectLines(tree);
    if (before.length !== 1 || before[0] !== 'Loading…') {
      throw new Error('initial paint did not show Loading…:\n' + before.join('\n'));
    }
    if (collectText(tree).join('\n').includes('No usage evidence yet')) {
      throw new Error('initial paint falsely claimed no usage evidence yet');
    }
    await flush();
    if (apiCalls.length !== 1
        || apiCalls[0] !== '/api/sessions/ses_g6a_coord/usage?scope=session&refresh=0') {
      throw new Error('unexpected mount auto-load paths: ' + JSON.stringify(apiCalls));
    }
    tree = context.__render(Usage.UsageEvidence, props);
    const lines = collectLines(tree);
    assertLoaded(lines, tree);
    const callsBeforeDetail = apiCalls.length;
    handlerFor(tree, 'Detail')();
    await flush();
    if (apiCalls.length !== callsBeforeDetail) {
      throw new Error('Detail duplicated an already-loaded request: '
        + JSON.stringify(apiCalls));
    }
    tree = context.__render(Usage.UsageEvidence, props);
    const text = collectText(tree).join('\n');
    if (!text.includes('ent_r8_coord_1')
        || !text.includes('tokens=1,000/200 [confirmed] cost=$0.003000 [calculated]')) {
      throw new Error('detail did not follow loaded report:\n' + text);
    }
  }

  // Hidden/closed telemetry drawer (active=false) must not issue any usage
  // request or surface an error, including across repeated state-poll renders.
  context.__resetHooks();
  resetApi('immediate');
  nextResponse = { ok: true, report: session };
  let drawerTree = null;
  const hiddenProps = {
    report: null, sessionId: 'ses_g6a_coord', compact: true, active: false,
  };
  drawerTree = context.__render(Usage.UsageEvidence, hiddenProps);
  await flush();
  drawerTree = context.__render(Usage.UsageEvidence, hiddenProps);
  if (apiCalls.length !== 0) {
    throw new Error('hidden drawer auto-loaded usage: ' + JSON.stringify(apiCalls));
  }
  if (collectText(drawerTree).join('\n').includes('Not authorized')) {
    throw new Error('hidden drawer surfaced an unauthorized error');
  }
  for (let i = 0; i < 4; i++) drawerTree = context.__render(Usage.UsageEvidence, hiddenProps);
  await flush();
  drawerTree = context.__render(Usage.UsageEvidence, hiddenProps);
  if (apiCalls.length !== 0) {
    throw new Error('hidden state-poll re-renders issued requests: '
      + JSON.stringify(apiCalls));
  }

  // Opening the drawer (active false->true) paints Loading then issues exactly
  // one session-scope GET and renders the settled summary without Detail/Refresh.
  const openDrawerProps = {
    report: null, sessionId: 'ses_g6a_coord', compact: true, active: true,
  };
  drawerTree = context.__render(Usage.UsageEvidence, openDrawerProps);
  if (!collectLines(drawerTree).some((line) => line.includes('Loading…'))
      || collectText(drawerTree).join('\n').includes('No usage evidence yet')) {
    throw new Error('opening drawer did not paint honest loading state:\n'
      + collectText(drawerTree).join('\n'));
  }
  await flush();
  if (apiCalls.length !== 1
      || apiCalls[0] !== '/api/sessions/ses_g6a_coord/usage?scope=session&refresh=0') {
    throw new Error('opening drawer request path: ' + JSON.stringify(apiCalls));
  }
  drawerTree = context.__render(Usage.UsageEvidence, openDrawerProps);
  const drawerLines = collectLines(drawerTree);
  expectLine(drawerLines, 'Usage evidence: wp9619.usage-report.v1 · revision 14'
    + ' · fresh · scope=session · timezone=UTC');
  expectLine(drawerLines, 'Known cost: $0.003000 [calculated]');
  expectLine(drawerLines, 'Headroom: bounded $0.019230 [confirmed]');

  // Reopening the drawer reuses the loaded report (no duplicate request).
  drawerTree = context.__render(Usage.UsageEvidence, hiddenProps);
  await flush();
  drawerTree = context.__render(Usage.UsageEvidence, openDrawerProps);
  await flush();
  drawerTree = context.__render(Usage.UsageEvidence, openDrawerProps);
  if (apiCalls.length !== 1) {
    throw new Error('reopening drawer duplicated usage request: ' + JSON.stringify(apiCalls));
  }
  expectLine(collectLines(drawerTree), 'Known cost: $0.003000 [calculated]');

  // Loading state stays honest while the mount request is pending.
  context.__resetHooks();
  resetApi('defer');
  let tree = context.__render(Usage.UsageEvidence,
    { report: null, sessionId: 'ses_g6a_coord', compact: true });
  await flush();
  if (pendingRequests.length !== 1
      || pendingRequests[0].path !== '/api/sessions/ses_g6a_coord/usage?scope=session&refresh=0') {
    throw new Error('mount auto-load did not issue one session request: '
      + JSON.stringify(pendingRequests.map((r) => r.path)));
  }
  tree = context.__render(Usage.UsageEvidence,
    { report: null, sessionId: 'ses_g6a_coord', compact: true });
  let loadingTree = collectText(tree).join('\n');
  if (!loadingTree.includes('Loading…')) {
    throw new Error('loading state missing while request pending:\n' + loadingTree);
  }
  if (collectLines(tree).some((line) => line.includes('No usage evidence yet'))) {
    throw new Error('loading placeholder showed empty evidence text:\n'
      + collectLines(tree).join('\n'));
  }
  pendingRequests.shift().resolve({ ok: true, report: populated });
  await flush();
  tree = context.__render(Usage.UsageEvidence,
    { report: null, sessionId: 'ses_g6a_coord', compact: true });
  assertLoaded(collectLines(tree), tree);

  // A usable summary already on props must not trigger a duplicate mount load.
  context.__resetHooks();
  resetApi('immediate');
  nextResponse = { ok: true, report: populated };
  const populatedProps = { report: populated, sessionId: 'ses_g6a_coord', compact: true };
  tree = context.__render(Usage.UsageEvidence, populatedProps);
  await flush();
  tree = context.__render(Usage.UsageEvidence, populatedProps);
  if (apiCalls.length !== 0) {
    throw new Error('mount duplicated a supplied report summary: ' + JSON.stringify(apiCalls));
  }
  assertLoaded(collectLines(tree), tree);

  // Stale props.report: Refresh replaces summary/contract using session scope.
  context.__resetHooks();
  resetApi('immediate');
  const staleProps = { report: stale, sessionId: 'ses_g6a_coord', compact: true };
  tree = context.__render(Usage.UsageEvidence, staleProps);
  const before = collectLines(tree);
  expectLine(before, 'Usage evidence: wp9619.usage-report.v0 · revision 3'
    + ' · stale · scope=session · timezone=UTC');
  expectLine(before, 'Known cost: $0.001000 [calculated]');
  if (interpolatedAfter(tree, 'data-contract=') !== 'wp9619.usage-report.v0') {
    throw new Error('stale initial contract not rendered');
  }
  nextResponse = { ok: true, report: populated };
  handlerFor(tree, 'Refresh')();
  await flush();
  if (apiCalls.length !== 1 || apiCalls[0] !== '/api/sessions/ses_g6a_coord/usage'
      + '?scope=session&refresh=1') {
    throw new Error('unexpected refresh paths: ' + JSON.stringify(apiCalls));
  }
  tree = context.__render(Usage.UsageEvidence, staleProps);
  const after = collectLines(tree);
  assertLoaded(after, tree);
  if (after.some((line) => line.includes('$0.001000')
      || line.includes('revision 3'))) {
    throw new Error('stale props summary survived refresh:\n' + after.join('\n'));
  }

  // Realistic session-style report (scope=session AND lineage root_task_id):
  // mount auto-load, Detail, Refresh and JSON/CSV export must stay session scope.
  context.__resetHooks();
  resetApi('immediate');
  nextResponse = { ok: true, report: session };
  const sessionProps = { report: null, sessionId: 'ses_g6a_coord', compact: true };
  tree = context.__render(Usage.UsageEvidence, sessionProps);
  await flush();
  if (apiCalls.length !== 1
      || apiCalls[0] !== '/api/sessions/ses_g6a_coord/usage?scope=session&refresh=0') {
    throw new Error('realistic session auto-load path: ' + JSON.stringify(apiCalls));
  }
  tree = context.__render(Usage.UsageEvidence, sessionProps);
  let realisticLines = collectLines(tree);
  expectLine(realisticLines, 'Usage evidence: wp9619.usage-report.v1 · revision 14'
    + ' · fresh · scope=session · timezone=UTC');
  expectLine(realisticLines, 'Coverage: dispatched=1 complete=1 partial=0 missing=0');
  expectLine(realisticLines, 'Known cost: $0.003000 [calculated]');
  expectLine(realisticLines, 'Headroom: bounded $0.019230 [confirmed]');
  rejectLine(realisticLines, 'Headroom: bounded $0.019230 [calculated]');

  // Manual Refresh is an explicit new request in the same session scope.
  nextResponse = { ok: true, report: session };
  handlerFor(tree, 'Refresh')();
  await flush();
  if (apiCalls.length !== 2
      || apiCalls[1] !== '/api/sessions/ses_g6a_coord/usage?scope=session&refresh=1') {
    throw new Error('refresh after auto-load changed scope: ' + JSON.stringify(apiCalls));
  }
  tree = context.__render(Usage.UsageEvidence, sessionProps);
  expectLine(collectLines(tree), 'Known cost: $0.003000 [calculated]');

  // Repeated state-poll renders (hidden drawer) must not trigger new requests.
  const callsAfterRefresh = apiCalls.length;
  for (let i = 0; i < 4; i++) tree = context.__render(Usage.UsageEvidence, sessionProps);
  await flush();
  tree = context.__render(Usage.UsageEvidence, sessionProps);
  if (apiCalls.length !== callsAfterRefresh) {
    throw new Error('state-poll re-renders issued requests: ' + JSON.stringify(apiCalls));
  }

  // JSON/CSV exports stay session scope and carry the one attempt row identity.
  nextResponse = {
    ok: true, filename: 'usage-ses_g6a_coord.json', content: JSON.stringify(session),
  };
  handlerForStatic(tree, 'JSON')();
  await flush();
  if (apiCalls.length !== 3
      || apiCalls[2] !== '/api/sessions/ses_g6a_coord/usage/export?format=json'
        + '&scope=session&refresh=0') {
    throw new Error('JSON export changed scope: ' + JSON.stringify(apiCalls));
  }
  if (!lastDownload || lastDownload.download !== 'usage-ses_g6a_coord.json') {
    throw new Error('JSON export filename missing: ' + JSON.stringify(lastDownload));
  }
  const downloadedJson = JSON.parse(lastBlobParts.join(''));
  if (downloadedJson.detail.attempts.length !== 1
      || downloadedJson.detail.attempts[0].entry_id !== 'ent_r8_coord_1'
      || downloadedJson.summary.known_cost.amount_micro_usd !== 3000) {
    throw new Error('JSON export row/totals mismatch: ' + lastBlobParts.join(''));
  }
  nextResponse = {
    ok: true, filename: 'usage-ses_g6a_coord.csv',
    content: 'entry_id,attempt_id\nent_r8_coord_1,att_r8_coord_1\n',
  };
  handlerForStatic(tree, 'CSV')();
  await flush();
  if (apiCalls.length !== 4
      || apiCalls[3] !== '/api/sessions/ses_g6a_coord/usage/export?format=csv'
        + '&scope=session&refresh=0') {
    throw new Error('CSV export changed scope: ' + JSON.stringify(apiCalls));
  }
  if (!lastDownload || lastDownload.download !== 'usage-ses_g6a_coord.csv'
      || !lastBlobParts.join('').includes('ent_r8_coord_1')) {
    throw new Error('CSV export row identity missing: '
      + JSON.stringify(lastDownload) + ' ' + lastBlobParts.join(''));
  }
  expectNoTreeCalls();

  // Parent rootTaskId prop must not promote a session report/request to tree.
  context.__resetHooks();
  resetApi('immediate');
  nextResponse = { ok: true, report: session };
  const rootPropSession = {
    report: null, sessionId: 'ses_g6a_coord', rootTaskId: 'parent_ROOT', compact: true,
  };
  tree = context.__render(Usage.UsageEvidence, rootPropSession);
  await flush();
  if (apiCalls.length !== 1
      || apiCalls[0] !== '/api/sessions/ses_g6a_coord/usage?scope=session&refresh=0') {
    throw new Error('parent root promoted session auto-load: ' + JSON.stringify(apiCalls));
  }
  tree = context.__render(Usage.UsageEvidence, rootPropSession);
  nextResponse = { ok: true, report: session };
  handlerFor(tree, 'Refresh')();
  await flush();
  if (apiCalls.length !== 2
      || apiCalls[1] !== '/api/sessions/ses_g6a_coord/usage?scope=session&refresh=1') {
    throw new Error('parent root promoted session Refresh: ' + JSON.stringify(apiCalls));
  }
  expectNoTreeCalls();

  // Explicit tree mode (scope=tree report/root) still requests tree scope.
  context.__resetHooks();
  resetApi('immediate');
  const treeReport = clone(session);
  treeReport.identity.query = { scope: 'tree', root_task_id: 'root_tree' };
  nextResponse = { ok: true, report: treeReport };
  const treeProps = {
    report: null, sessionId: 'ses_g6a_coord', scope: 'tree',
    rootTaskId: 'root_tree', compact: true,
  };
  tree = context.__render(Usage.UsageEvidence, treeProps);
  await flush();
  if (apiCalls.length !== 1
      || apiCalls[0] !== '/api/sessions/ses_g6a_coord/usage'
        + '?scope=tree&tree=root_tree&refresh=0') {
    throw new Error('explicit tree auto-load path: ' + JSON.stringify(apiCalls));
  }
  tree = context.__render(Usage.UsageEvidence, treeProps);
  expectLine(collectLines(tree), 'Usage evidence: wp9619.usage-report.v1 · revision 14'
    + ' · fresh · scope=tree · timezone=UTC');
  nextResponse = { ok: true, report: treeReport };
  handlerFor(tree, 'Refresh')();
  await flush();
  if (apiCalls.length !== 2
      || apiCalls[1] !== '/api/sessions/ses_g6a_coord/usage'
        + '?scope=tree&tree=root_tree&refresh=1') {
    throw new Error('explicit tree Refresh path: ' + JSON.stringify(apiCalls));
  }
  tree = context.__render(Usage.UsageEvidence, treeProps);
  nextResponse = {
    ok: true, filename: 'usage-ses_g6a_coord.json', content: JSON.stringify(treeReport),
  };
  handlerForStatic(tree, 'JSON')();
  await flush();
  if (apiCalls.length !== 3
      || apiCalls[2] !== '/api/sessions/ses_g6a_coord/usage/export?format=json'
        + '&scope=tree&tree=root_tree&refresh=0') {
    throw new Error('explicit tree export path: ' + JSON.stringify(apiCalls));
  }

  // Explicit tree mode from a supplied tree report (no scope prop) still works.
  context.__resetHooks();
  resetApi('immediate');
  const treeReportProps = {
    report: treeReport, sessionId: 'ses_g6a_coord', compact: true,
  };
  tree = context.__render(Usage.UsageEvidence, treeReportProps);
  await flush();
  tree = context.__render(Usage.UsageEvidence, treeReportProps);
  nextResponse = { ok: true, report: treeReport };
  handlerFor(tree, 'Refresh')();
  await flush();
  if (apiCalls.length !== 1
      || apiCalls[0] !== '/api/sessions/ses_g6a_coord/usage'
        + '?scope=tree&tree=root_tree&refresh=1') {
    throw new Error('supplied tree report Refresh path: ' + JSON.stringify(apiCalls));
  }

  // sessionId change resets detail/summary and reloads the new authorized session.
  context.__resetHooks();
  resetApi('immediate');
  nextResponse = { ok: true, report: populated };
  const propsA = { report: null, sessionId: 'ses_g6a_coord', compact: true };
  tree = context.__render(Usage.UsageEvidence, propsA);
  await flush();
  tree = context.__render(Usage.UsageEvidence, propsA);
  assertLoaded(collectLines(tree), tree);
  handlerFor(tree, 'Detail')();
  await flush();
  tree = context.__render(Usage.UsageEvidence, propsA);
  if (!collectText(tree).join('\n').includes('ent_r8_coord_1')) {
    throw new Error('session A detail missing before switch');
  }
  const reportB = sessionBReport();
  nextResponse = { ok: true, report: reportB };
  const propsB = { report: null, sessionId: 'ses_B', compact: true };
  tree = context.__render(Usage.UsageEvidence, propsB);
  const staleSwitch = JSON.stringify(tree);
  if (staleSwitch.includes('ent_r8_coord_1')
      || staleSwitch.includes('revision 14')
      || staleSwitch.includes('$0.003000')) {
    throw new Error('stale session A detail/summary rendered for session B: ' + staleSwitch);
  }
  if (!collectText(tree).join('\n').includes('Loading…')) {
    throw new Error('session switch did not paint loading while reloading');
  }
  await flush();
  if (apiCalls.length !== 2
      || apiCalls[1] !== '/api/sessions/ses_B/usage?scope=session&refresh=0') {
    throw new Error('session switch reload paths: ' + JSON.stringify(apiCalls));
  }
  tree = context.__render(Usage.UsageEvidence, propsB);
  const linesB = collectLines(tree);
  if (linesB.includes('No usage evidence yet')) {
    throw new Error('session B summary still empty:\n' + linesB.join('\n'));
  }
  expectLine(linesB, 'Usage evidence: wp9619.usage-report.v1 · revision 22'
    + ' · fresh · scope=session · timezone=UTC');
  expectLine(linesB, 'Known cost: $0.004000 [calculated]');
  expectLine(linesB, 'Cumulative tokens: 2,000 in / 100 out / 0 cached'
    + ' / 0 cache-write [confirmed]');
  rejectLine(linesB, 'revision 14');
  rejectLine(linesB, '$0.003000');
  const textB = collectText(tree).join('\n');
  if (!textB.includes('ent_session_b') || textB.includes('ent_r8_coord_1')) {
    throw new Error('session B detail followed stale session:\n' + textB);
  }

  // Stale same-object props.report after sessionId switch: reload and keep
  // Refresh/Export on session scope, never the old lineage root.
  context.__resetHooks();
  resetApi('immediate');
  nextResponse = { ok: true, report: populated };
  const oldReportA = sessionQueryFixtures(clone(session), 'ses_A');
  oldReportA.identity.query = {
    scope: 'session', root_task_id: 'root_OLD_A', session_id: 'ses_A',
  };
  const oldReportProps = { report: oldReportA, sessionId: 'ses_A', compact: true };
  tree = context.__render(Usage.UsageEvidence, oldReportProps);
  await flush();
  tree = context.__render(Usage.UsageEvidence, oldReportProps);
  nextResponse = { ok: true, report: reportB };
  const switchedWithOldProp = { report: oldReportA, sessionId: 'ses_B', compact: true };
  tree = context.__render(Usage.UsageEvidence, switchedWithOldProp);
  if (JSON.stringify(tree).includes('ent_r8_coord_1')
      || JSON.stringify(tree).includes('revision 14')) {
    throw new Error('stale props.report leaked after sessionId change: ' + JSON.stringify(tree));
  }
  await flush();
  if (apiCalls.length !== 1
      || apiCalls[0] !== '/api/sessions/ses_B/usage?scope=session&refresh=0') {
    throw new Error('sessionId change with stale props.report paths: '
      + JSON.stringify(apiCalls));
  }
  tree = context.__render(Usage.UsageEvidence, switchedWithOldProp);
  const switchedLines = collectLines(tree);
  expectLine(switchedLines, 'Usage evidence: wp9619.usage-report.v1 · revision 22'
    + ' · fresh · scope=session · timezone=UTC');
  expectLine(switchedLines, 'Known cost: $0.004000 [calculated]');
  rejectLine(switchedLines, 'revision 14');
  nextResponse = { ok: true, report: reportB };
  handlerFor(tree, 'Refresh')();
  await flush();
  if (apiCalls.length !== 2
      || apiCalls[1] !== '/api/sessions/ses_B/usage?scope=session&refresh=1') {
    throw new Error('refresh after session switch used stale root: '
      + JSON.stringify(apiCalls));
  }
  tree = context.__render(Usage.UsageEvidence, switchedWithOldProp);
  nextResponse = { ok: true, filename: 'usage-ses_B.json', content: '{}' };
  handlerForStatic(tree, 'JSON')();
  await flush();
  if (apiCalls.length !== 3
      || apiCalls[2] !== '/api/sessions/ses_B/usage/export?format=json'
        + '&scope=session&refresh=0') {
    throw new Error('export after session switch used stale root: '
      + JSON.stringify(apiCalls));
  }
  expectNoTreeCalls();

  // Changed-object stale props.report (new object containing prior session data)
  // must not render as current and must reload the new session.
  context.__resetHooks();
  resetApi('immediate');
  const staleOldProps = { report: oldReportA, sessionId: 'ses_A', compact: true };
  tree = context.__render(Usage.UsageEvidence, staleOldProps);
  await flush();
  tree = context.__render(Usage.UsageEvidence, staleOldProps);
  expectLine(collectLines(tree), 'Usage evidence: wp9619.usage-report.v1 · revision 14'
    + ' · fresh · scope=session · timezone=UTC');
  const changedStale = clone(oldReportA);
  nextResponse = { ok: true, report: reportB };
  const changedStaleProps = {
    report: changedStale, sessionId: 'ses_B', compact: true,
  };
  tree = context.__render(Usage.UsageEvidence, changedStaleProps);
  if (JSON.stringify(tree).includes('ent_r8_coord_1')
      || JSON.stringify(tree).includes('revision 14')
      || JSON.stringify(tree).includes('root_OLD_A')) {
    throw new Error('changed-object stale props leaked into current render: '
      + JSON.stringify(tree));
  }
  await flush();
  if (apiCalls.length !== 1
      || apiCalls[0] !== '/api/sessions/ses_B/usage?scope=session&refresh=0') {
    throw new Error('changed-object stale props did not reload B: '
      + JSON.stringify(apiCalls));
  }
  tree = context.__render(Usage.UsageEvidence, changedStaleProps);
  expectLine(collectLines(tree), 'Usage evidence: wp9619.usage-report.v1 · revision 22'
    + ' · fresh · scope=session · timezone=UTC');
  rejectLine(collectLines(tree), 'revision 14');

  // A->B->A with delayed responses: late old A/B results and late errors never
  // overwrite the current A render.
  context.__resetHooks();
  resetApi('defer');
  const delayedA = { report: null, sessionId: 'ses_A', compact: true };
  const delayedB = { report: null, sessionId: 'ses_B', compact: true };
  tree = context.__render(Usage.UsageEvidence, delayedA);
  await flush();
  if (pendingRequests.length !== 1
      || pendingRequests[0].path !== '/api/sessions/ses_A/usage?scope=session&refresh=0') {
    throw new Error('A request missing: ' + JSON.stringify(pendingRequests.map((r) => r.path)));
  }
  const reqA1 = pendingRequests.shift();
  tree = context.__render(Usage.UsageEvidence, delayedB);
  await flush();
  if (pendingRequests.length !== 1
      || pendingRequests[0].path !== '/api/sessions/ses_B/usage?scope=session&refresh=0') {
    throw new Error('B request missing: ' + JSON.stringify(pendingRequests.map((r) => r.path)));
  }
  const reqB = pendingRequests.shift();
  tree = context.__render(Usage.UsageEvidence, delayedA);
  if (JSON.stringify(tree).includes('revision 14')
      || !collectText(tree).join('\n').includes('Loading…')) {
    throw new Error('A->B->A switch did not reset to loading: ' + JSON.stringify(tree));
  }
  await flush();
  if (pendingRequests.length !== 1
      || pendingRequests[0].path !== '/api/sessions/ses_A/usage?scope=session&refresh=0') {
    throw new Error('A2 request missing: ' + JSON.stringify(pendingRequests.map((r) => r.path)));
  }
  const reqA2 = pendingRequests.shift();
  const reportA2 = variantReport(44, 5000, 'ent_A2', 'ses_A');
  reqA2.resolve({ ok: true, report: reportA2 });
  await flush();
  tree = context.__render(Usage.UsageEvidence, delayedA);
  expectLine(collectLines(tree), 'Usage evidence: wp9619.usage-report.v1 · revision 44'
    + ' · fresh · scope=session · timezone=UTC');
  expectLine(collectLines(tree), 'Known cost: $0.005000 [calculated]');
  const reportA1 = variantReport(11, 1000, 'ent_A1', 'ses_A');
  reqA1.resolve({ ok: true, report: reportA1 });
  reqB.resolve({ ok: true, report: reportB });
  await flush();
  tree = context.__render(Usage.UsageEvidence, delayedA);
  const lateText = collectText(tree).join('\n');
  const lateLines = collectLines(tree);
  if (lateLines.some((line) => line.includes('revision 11')
      || line.includes('revision 22') || line.includes('$0.001000'))
      || lateText.includes('ent_A1') || lateText.includes('ent_session_b')) {
    throw new Error('late A/B response overwrote current A: ' + lateText);
  }
  expectLine(lateLines, 'Usage evidence: wp9619.usage-report.v1 · revision 44'
    + ' · fresh · scope=session · timezone=UTC');
  expectLine(lateLines, 'Known cost: $0.005000 [calculated]');

  // Late errors from an old session must not surface in the current session.
  context.__resetHooks();
  resetApi('defer');
  tree = context.__render(Usage.UsageEvidence, delayedA);
  await flush();
  const oldAReq = pendingRequests.shift();
  tree = context.__render(Usage.UsageEvidence, delayedB);
  await flush();
  const oldBReq = pendingRequests.shift();
  oldAReq.reject(new Error('old session A failure'));
  await flush();
  tree = context.__render(Usage.UsageEvidence, delayedB);
  if (collectText(tree).join('\n').includes('old session A failure')) {
    throw new Error('late old-session error leaked into current session');
  }
  oldBReq.resolve({ ok: true, report: reportB });
  await flush();
  tree = context.__render(Usage.UsageEvidence, delayedB);
  expectLine(collectLines(tree), 'Usage evidence: wp9619.usage-report.v1 · revision 22'
    + ' · fresh · scope=session · timezone=UTC');

  // Old export errors are not shown in a newly switched session.
  context.__resetHooks();
  resetApi('immediate');
  const exportAProps = { report: oldReportA, sessionId: 'ses_A', compact: true };
  tree = context.__render(Usage.UsageEvidence, exportAProps);
  await flush();
  tree = context.__render(Usage.UsageEvidence, exportAProps);
  responseMode = 'defer';
  handlerForStatic(tree, 'JSON')();
  await flush();
  if (pendingRequests.length !== 1
      || !pendingRequests[0].path.includes('format=json&scope=session&refresh=0')) {
    throw new Error('old export request missing: '
      + JSON.stringify(pendingRequests.map((r) => r.path)));
  }
  const oldExport = pendingRequests.shift();
  responseMode = 'immediate';
  nextResponse = { ok: true, report: reportB };
  tree = context.__render(Usage.UsageEvidence, delayedB);
  await flush();
  tree = context.__render(Usage.UsageEvidence, delayedB);
  oldExport.reject(new Error('old export failure'));
  await flush();
  tree = context.__render(Usage.UsageEvidence, delayedB);
  if (collectText(tree).join('\n').includes('old export failure')) {
    throw new Error('old export error leaked into current session');
  }
  expectLine(collectLines(tree), 'Known cost: $0.004000 [calculated]');

  // Failed auto-load keeps the actionable error visible, manual Refresh retries
  // it, and a later success recovers the current session cleanly.
  context.__resetHooks();
  resetApi('immediate');
  nextResponse = { ok: false, detail: 'denied' };
  const errorProps = { report: null, sessionId: 'ses_g6a_coord', compact: true };
  tree = context.__render(Usage.UsageEvidence, errorProps);
  await flush();
  tree = context.__render(Usage.UsageEvidence, errorProps);
  if (!JSON.stringify(tree).includes('denied')) {
    throw new Error('auto-load error state lost: ' + JSON.stringify(tree));
  }
  if (apiCalls.length !== 1) {
    throw new Error('auto-load error duplicated request: ' + JSON.stringify(apiCalls));
  }
  handlerFor(tree, 'Refresh')();
  await flush();
  tree = context.__render(Usage.UsageEvidence, errorProps);
  const errorTree = JSON.stringify(tree);
  if (!errorTree.includes('denied')) throw new Error('error state lost: ' + errorTree);
  if (apiCalls.length !== 2 || apiCalls[1] !== '/api/sessions/ses_g6a_coord/usage'
      + '?scope=session&refresh=1') {
    throw new Error('error refresh path: ' + JSON.stringify(apiCalls));
  }
  nextResponse = { ok: true, report: populated };
  handlerFor(tree, 'Refresh')();
  await flush();
  tree = context.__render(Usage.UsageEvidence, errorProps);
  if (JSON.stringify(tree).includes('denied')) {
    throw new Error('current-session error did not recover: ' + JSON.stringify(tree));
  }
  assertLoaded(collectLines(tree), tree);

  // Empty/unauthorized sessionId fails gracefully without calling the API.
  context.__resetHooks();
  resetApi('immediate');
  nextResponse = { ok: true, report: populated };
  const unauthorizedProps = { report: null, sessionId: '', compact: true };
  tree = context.__render(Usage.UsageEvidence, unauthorizedProps);
  await flush();
  tree = context.__render(Usage.UsageEvidence, unauthorizedProps);
  if (apiCalls.length !== 0) {
    throw new Error('empty sessionId issued an API request: ' + JSON.stringify(apiCalls));
  }
  if (!collectText(tree).join('\n').includes('Not authorized for this session')) {
    throw new Error('unauthorized state missing: ' + collectText(tree).join('\n'));
  }

  console.log('usage evidence load regression OK');
}

main().catch((err) => {
  console.error(err && err.stack || err);
  process.exit(1);
});
"""

def _harness_source() -> str:
    source = USAGE_JS.read_text(encoding="utf-8")
    import re
    hook_prelude = """const html = (strings, ...values) => ({ strings, values });
const __hookState = [];
const __effectSlots = [];
const __effectCleanups = [];
const __pendingEffects = [];
let __hookIndex = 0;
let __effectFlushScheduled = false;
const useState = (initial) => {
  const i = __hookIndex++;
  if (!(i in __hookState)) {
    __hookState[i] = typeof initial === 'function' ? initial() : initial;
  }
  const set = (value) => {
    __hookState[i] = typeof value === 'function' ? value(__hookState[i]) : value;
  };
  return [__hookState[i], set];
};
const useEffect = (effect, deps) => {
  const i = __hookIndex++;
  const prev = __effectSlots[i];
  const nextDeps = Array.isArray(deps) ? deps.slice() : null;
  const changed = !prev || !nextDeps || !prev.deps
    || prev.deps.length !== nextDeps.length
    || nextDeps.some((item, j) => !Object.is(item, prev.deps[j]));
  if (!changed) {
    prev.effect = effect;
    return;
  }
  __effectSlots[i] = { deps: nextDeps, effect };
  if (!__pendingEffects.includes(i)) __pendingEffects.push(i);
  if (!__effectFlushScheduled) {
    __effectFlushScheduled = true;
    Promise.resolve().then(() => {
      __effectFlushScheduled = false;
      const pending = __pendingEffects.splice(0);
      for (const slotIndex of pending) {
        const slot = __effectSlots[slotIndex];
        if (!slot) continue;
        if (typeof __effectCleanups[slotIndex] === 'function') {
          __effectCleanups[slotIndex]();
        }
        const out = slot.effect();
        __effectCleanups[slotIndex] = typeof out === 'function' ? out : null;
      }
    });
  }
};
const __render = (Component, props) => {
  __hookIndex = 0;
  return Component(props);
};
const __resetHooks = () => {
  for (const cleanup of __effectCleanups) {
    if (typeof cleanup === 'function') cleanup();
  }
  __hookState.length = 0;
  __effectSlots.length = 0;
  __effectCleanups.length = 0;
  __pendingEffects.length = 0;
  __effectFlushScheduled = false;
  __hookIndex = 0;
};
"""
    source, count = re.subn(
        r"import \{[^}]*\} from '\.\./vendor\.js';",
        lambda _m: hook_prelude.rstrip("\n"),
        source,
        count=1,
    )
    assert count == 1, "expected vendor import line"
    source = source.replace(
        "import { PDC } from '../app.js';", "const PDC = globalThis.PDC;")
    source = source.replace("export {", "globalThis.Usage = {")
    source += "\nglobalThis.__render = __render;\nglobalThis.__resetHooks = __resetHooks;\n"
    return source


def _run_node(td: Path, source: str) -> subprocess.CompletedProcess[str]:
    module = td / "usage.mjs"
    populated = td / "populated.json"
    stale = td / "stale.json"
    runner = td / "runner.cjs"
    module.write_text(source, encoding="utf-8")
    populated.write_text(json.dumps(POPULATED_REPORT), encoding="utf-8")
    stale.write_text(json.dumps(STALE_REPORT), encoding="utf-8")
    runner.write_text(RUNNER, encoding="utf-8")
    return subprocess.run(
        ["node", str(runner), str(module), str(populated), str(stale)],
        text=True, encoding="utf-8", capture_output=True, timeout=20, check=False)


def test_usage_evidence_summary_and_contract_follow_loaded_report(tmp_path):
    source = _harness_source()
    result = _run_node(tmp_path, source)
    assert result.returncode == 0, result.stderr + result.stdout
    assert "usage evidence load regression OK" in result.stdout


def test_plan_and_chat_pass_explicit_scope_without_promoting_session_roots():
    plan = (ROOT / "pedacito/gui/static/views/plan.js").read_text(encoding="utf-8")
    chat = (ROOT / "pedacito/gui/static/views/chat.js").read_text(encoding="utf-8")
    assert "const usageScope = String(usageQuery.scope || '').toLowerCase() === 'tree'" in plan
    assert "const usageRoot = usageScope === 'tree'" in plan
    assert "scope=${usageScope} rootTaskId=${usageRoot} active=${open} />" in plan
    assert "rootTaskId=${(s.usage_evidence?.identity?.query || {}).root_task_id || ''}" not in plan
    assert "const usageReportScope = String(usageQuery.scope || '').toLowerCase();" in chat
    assert "const usageScope = usageReportScope === 'tree' ? 'tree' : 'session';" in chat
    assert "scope=${usageScope} rootTaskId=${usageRoot}" in chat
    assert "rootTaskId=${stats.usage_root_task_id || ''}" not in chat
