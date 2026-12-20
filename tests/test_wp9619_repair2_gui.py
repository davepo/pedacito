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
let nextResponse = null;
const context = {
  console,
  PDC: {
    t: (key, vars, fallback) => fallback || key,
    fmtInt: (value) => Number(value || 0).toLocaleString('en-US'),
    h: (tag, props, ...children) => ({ tag, props, children }),
    api: (path) => {
      apiCalls.push(path);
      return Promise.resolve(nextResponse || { ok: false, detail: 'unexpected' });
    },
  },
  Blob: function () {}, URL: {}, document: undefined, setTimeout,
};
vm.createContext(context);
vm.runInContext(fs.readFileSync(process.argv[2], 'utf8'), context);
const Usage = context.Usage;
const populated = JSON.parse(fs.readFileSync(process.argv[3], 'utf8'));
const stale = JSON.parse(fs.readFileSync(process.argv[4], 'utf8'));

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

function expectLine(lines, needle) {
  if (!lines.some((line) => line.includes(needle))) {
    throw new Error('missing summary text ' + JSON.stringify(needle)
      + ' in:\n' + lines.join('\n'));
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
  // Initial null report: toggle (Detail) triggers the unrefreshed load path.
  for (const initialReport of [null, {}]) {
    context.__resetHooks();
    apiCalls.length = 0;
    nextResponse = { ok: true, report: populated };
    const props = { report: initialReport, sessionId: 'ses_g6a_coord', compact: true };
    let tree = context.__render(Usage.UsageEvidence, props);
    if (interpolatedAfter(tree, 'data-contract=') !== 'unknown') {
      throw new Error('initial data-contract was not unknown');
    }
    if (initialReport === null) {
      const before = collectLines(tree);
      if (before.length !== 1 || before[0] !== 'No usage evidence yet') {
        throw new Error('initial empty summary regressed:\n' + before.join('\n'));
      }
    }
    handlerFor(tree, 'Detail')();
    await flush();
    if (apiCalls[0] !== '/api/sessions/ses_g6a_coord/usage?scope=session&refresh=0') {
      throw new Error('unexpected toggle load path: ' + apiCalls[0]);
    }
    tree = context.__render(Usage.UsageEvidence, props);
    const lines = collectLines(tree);
    assertLoaded(lines, tree);
    const text = collectText(tree).join('\n');
    if (!text.includes('ent_r8_coord_1')
        || !text.includes('tokens=1,000/200 [confirmed] cost=$0.003000 [calculated]')) {
      throw new Error('detail did not follow loaded report:\n' + text);
    }
  }

  // Stale props.report: Refresh replaces summary and contract with loaded report.
  context.__resetHooks();
  apiCalls.length = 0;
  const staleProps = { report: stale, sessionId: 'ses_g6a_coord', compact: true };
  let tree = context.__render(Usage.UsageEvidence, staleProps);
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
  if (apiCalls[0] !== '/api/sessions/ses_g6a_coord/usage'
      + '?scope=tree&tree=camp_g6a_nested&refresh=1') {
    throw new Error('unexpected refresh path: ' + apiCalls[0]);
  }
  tree = context.__render(Usage.UsageEvidence, staleProps);
  const after = collectLines(tree);
  assertLoaded(after, tree);
  if (after.some((line) => line.includes('$0.001000')
      || line.includes('revision 3'))) {
    throw new Error('stale props summary survived refresh:\n' + after.join('\n'));
  }

  // Failed load keeps the actionable error and does not crash.
  context.__resetHooks();
  apiCalls.length = 0;
  nextResponse = { ok: false, detail: 'denied' };
  const errorProps = { report: null, sessionId: 'ses_g6a_coord', compact: true };
  tree = context.__render(Usage.UsageEvidence, errorProps);
  handlerFor(tree, 'Refresh')();
  await flush();
  tree = context.__render(Usage.UsageEvidence, errorProps);
  const errorTree = JSON.stringify(tree);
  if (!errorTree.includes('denied')) throw new Error('error state lost: ' + errorTree);

  console.log('usage evidence load regression OK');
}

main().catch((err) => {
  console.error(err && err.stack || err);
  process.exit(1);
});
"""


def _harness_source() -> str:
    source = USAGE_JS.read_text(encoding="utf-8")
    source = source.replace(
        "import { html, useState } from '../vendor.js';",
        "const html = (strings, ...values) => ({ strings, values });\n"
        "const __hookState = [];\n"
        "let __hookIndex = 0;\n"
        "const useState = (initial) => {\n"
        "  const i = __hookIndex++;\n"
        "  if (!(i in __hookState)) __hookState[i] = initial;\n"
        "  const set = (value) => {\n"
        "    __hookState[i] = typeof value === 'function' ? value(__hookState[i]) : value;\n"
        "  };\n"
        "  return [__hookState[i], set];\n"
        "};\n"
        "const __render = (Component, props) => {\n"
        "  __hookIndex = 0;\n"
        "  return Component(props);\n"
        "};\n"
        "const __resetHooks = () => {\n"
        "  __hookState.length = 0;\n"
        "  __hookIndex = 0;\n"
        "};")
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


