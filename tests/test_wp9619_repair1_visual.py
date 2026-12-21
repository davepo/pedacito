"""WP-9619 Repair 1 visual regressions for independent findings F10/F12."""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import billing  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.gui import core  # noqa: E402
from pedacito.gui.routes import sessions as session_routes  # noqa: E402
from pedacito.session_store import SessionStore  # noqa: E402
from pedacito.tui import TuiSession  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
R7_USAGE = {
    "prompt_tokens": 1000,
    "completion_tokens": 200,
    "cached_tokens": 400,
    "reasoning_tokens": 80,
    "total_tokens": 1200,
}


def _cfg() -> Config:
    cfg = Config()
    cfg.base_url = "http://127.0.0.1:9999/v1"
    cfg.provider = "openai"
    cfg.model = "gpt-mock"
    cfg.tier = "hosted"
    cfg.active_tier = "hosted"
    cfg.active_profile = "mock"
    cfg.api_key = "sk-mock-wp9619-visual-00000000000"
    cfg.log_sessions = False
    cfg.log_events = False
    cfg.circuit_breaker = False
    cfg.price_input_per_mtok = 2.0
    cfg.price_output_per_mtok = 8.0
    cfg.price_cached_per_mtok = 0.5
    cfg.price_cache_write_per_mtok = 8.0
    for key in ("price_input_per_mtok", "price_output_per_mtok",
                "price_cached_per_mtok", "price_cache_write_per_mtok"):
        cfg.sources[key] = "profile 'mock' (explicit)"
    return cfg


def _settle(ledger, cfg: Config, **lineage: str) -> None:
    quote = billing.quote_attempt(
        cfg,
        payload={"model": cfg.model,
                 "messages": [{"role": "user", "content": "private prompt"}]},
        max_tokens=200,
        wire_model=cfg.model,
        **lineage,
    )
    reservation = ledger.reserve(quote)
    ledger.mark_dispatched(reservation)
    cost = billing.compute_actual_cost(quote, dict(R7_USAGE))
    ledger.settle(reservation, cost, seconds=0.1)


def test_f10_active_parent_and_durable_subagent_descendants_both_scopes(
        tmp_path, monkeypatch):
    root = tmp_path / "proj"
    root.mkdir()
    with SessionStore(root) as store:
        parent = store.create_session(title="parent", mode="gui").session_id
        sibling = store.create_session(title="sibling", mode="gui").session_id
    cfg = _cfg()
    ledger = billing.create_task_ledger(
        parent, workspace_root=root, strict=False, max_cost_usd=0.0)
    common = {"root_task_id": parent, "project_id": "proj_a",
              "campaign_id": "camp_a"}
    _settle(ledger, cfg, session_id=parent, child_id="", parent_task_id="",
            **common)
    # SessionContext subagents are deliberately absent from SessionStore.
    _settle(ledger, cfg, session_id="sub_ctx_999", child_id="child_1",
            parent_task_id=parent, **common)
    _settle(ledger, cfg, session_id="sub_ctx_grandchild", child_id="child_2",
            parent_task_id="child_1", **common)

    state = core.STATE
    with state.lock:
        state.root = root
        state.threads[state.thread_id]["session_store_id"] = parent
    monkeypatch.setattr(session_routes, "STATE", state)
    monkeypatch.setattr(session_routes, "_project_root", lambda: root,
                        raising=False)

    for scope in ("session", "tree"):
        query = {"scope": [scope], "timezone": ["UTC"]}
        if scope == "tree":
            query["tree"] = [parent]
        code, payload = session_routes._sessions_usage(parent, query)
        assert code == 200, (scope, payload)
        report = payload["report"]
        assert report["summary"]["known_cost"]["amount_micro_usd"] == 9000
        assert report["coverage"]["complete"] == 3
        assert {row["session_id"] for row in report["detail"]["attempts"]} == {
            parent, "sub_ctx_999", "sub_ctx_grandchild",
        }
        assert "private prompt" not in json.dumps(payload)

    code, payload = session_routes._sessions_usage(
        sibling, {"scope": ["session"]})
    assert code == 403
    assert "report" not in payload
    for query in ({"scope": ["project"]}, {"scope": ["campaign"]},
                  {"scope": ["session"], "project_id": ["proj_b"]},
                  {"scope": ["session"], "campaign_id": ["camp_b"]}):
        code, payload = session_routes._sessions_usage(parent, query)
        assert code == 403, (query, payload)
        assert "report" not in payload

    # Even a foreign project/campaign row linked to the active root remains
    # refused; no whole-ledger or scoped totals accompany an authorization error.
    _settle(ledger, cfg, session_id="foreign_ctx", child_id="foreign_child",
            parent_task_id=parent, root_task_id=parent,
            project_id="proj_b", campaign_id="camp_b")
    for scope in ("session", "tree"):
        query = {"scope": [scope]}
        if scope == "tree":
            query["tree"] = [parent]
        code, payload = session_routes._sessions_usage(parent, query)
        assert code == 403, (scope, payload)
        assert "report" not in payload
        assert "known_cost" not in json.dumps(payload)

    # A SessionStore sibling cannot disguise itself as a SessionContext child.
    _settle(ledger, cfg, session_id=sibling, child_id="sibling_child",
            parent_task_id=parent, root_task_id=parent,
            project_id="proj_a", campaign_id="camp_a")
    code, payload = session_routes._sessions_usage(
        parent, {"scope": ["tree"], "tree": [parent]})
    assert code == 403
    assert "report" not in payload


def _tui(lang: str) -> TuiSession:
    session = object.__new__(TuiSession)
    session.lang = lang
    return session


def _cost_report(amount: int, *, settled: int = 1, complete: int = 1,
                 missing: int = 0, partial: int = 0,
                 source: str = "calculated_from_reported_usage") -> dict:
    return {
        "summary": {
            "known_cost": {
                "amount_micro_usd": amount,
                "settled_attempts": settled,
                "source": source,
            },
            "missing_receipts": missing,
        },
        "coverage": {"complete": complete, "missing": missing,
                     "partial": partial},
    }


def test_f12_tui_incomplete_cost_requires_at_least_and_localizes_canonical_keys():
    for partial in (0, 1):
        missing = 1 - partial
        report = _cost_report(3000, missing=missing, partial=partial)
        english = _tui("en")._usage_cost_text(report)
        spanish = _tui("es")._usage_cost_text(report)
        assert english == "$0.003000 [calculated] [at least]"
        assert spanish == "$0.003000 [calculado] [al menos]"
        assert "confirmed zero" not in english
        assert "cero confirmado" not in spanish

        zero = _cost_report(0, missing=missing, partial=partial)
        assert _tui("en")._usage_cost_text(zero) == \
            "$0.000000 [calculated] [at least]"
        assert _tui("es")._usage_cost_text(zero) == \
            "$0.000000 [calculado] [al menos]"

    complete_zero = _cost_report(0)
    assert _tui("en")._usage_cost_text(complete_zero) == \
        "$0.000000 [confirmed zero]"
    assert _tui("es")._usage_cost_text(complete_zero) == \
        "$0.000000 [cero confirmado]"
    incomplete_zero_en = ("unknown (no settled attempts; incomplete coverage; "
                          "pending exposure below)")
    incomplete_zero_es = ("desconocido (no settled attempts; incomplete "
                          "coverage; pending exposure below)")
    assert _tui("en")._usage_cost_text(
        _cost_report(0, settled=0, complete=0, missing=1)) == incomplete_zero_en
    assert _tui("es")._usage_cost_text(
        _cost_report(0, settled=0, complete=0, missing=1)) == incomplete_zero_es

    corrected = _cost_report(3100, source="provider_corrected")
    assert _tui("en")._usage_cost_text(corrected) == \
        "$0.003100 [provider-corrected]"
    assert _tui("es")._usage_cost_text(corrected) == \
        "$0.003100 [corregido por el proveedor]"


def test_f12_production_javascript_uses_canonical_keys_for_en_and_es():
    source = (ROOT / "pedacito/gui/static/views/usage.js").read_text(
        encoding="utf-8")
    source = source.replace(
        "import { html, useEffect, useState } from '../vendor.js';",
        "const html = (strings, ...values) => ({strings, values});"
        "const useState = (value) => [value, () => {}];"
        "const useEffect = () => {};")
    source = source.replace(
        "import { PDC } from '../app.js';", "const PDC = globalThis.PDC;")
    source = source.replace("export {", "globalThis.Usage = {")
    runner = r"""
const fs = require('fs');
const vm = require('vm');
const catalogs = {
  en: JSON.parse(fs.readFileSync(process.argv[3], 'utf8')),
  es: JSON.parse(fs.readFileSync(process.argv[4], 'utf8')),
};
const context = {
  console,
  PDC: {
    t: (key, vars, fallback) => {
      const value = catalogs[context.lang][key];
      return value == null ? (fallback || key) : value;
    },
    fmtInt: (value) => String(Number(value || 0)),
    h: (tag, props, ...children) => ({tag, props, children}),
    api: () => Promise.resolve({ok: false}),
  },
  lang: 'en', Blob: function () {}, URL: {}, document: undefined, setTimeout,
};
vm.createContext(context);
vm.runInContext(fs.readFileSync(process.argv[2], 'utf8'), context);
const expected = {
  en: {calculated: 'calculated', reported: 'reported', atLeast: 'at least',
    corrected: 'provider-corrected', zero: 'confirmed zero', unknown: 'unknown'},
  es: {calculated: 'calculado', reported: 'reportado', atLeast: 'al menos',
    corrected: 'corregido por el proveedor', zero: 'cero confirmado',
    unknown: 'desconocido'},
};
function cost(source, amount = 3000, missing = 0) {
  return {summary: {known_cost: {amount_micro_usd: amount, settled_attempts: 1,
    source}}, coverage: {complete: 1, missing, partial: 0}};
}
for (const lang of ['en', 'es']) {
  context.lang = lang;
  const e = expected[lang];
  const calculated = context.Usage.knownCost(cost('calculated_from_reported_usage'));
  if (calculated !== `$0.003000 [${e.calculated}]`) throw new Error(calculated);
  if (calculated.includes(e.reported)) throw new Error(calculated);
  const reported = context.Usage.knownCost(cost('provider_reported'));
  if (reported !== `$0.003000 [${e.reported}]`) throw new Error(reported);
  const corrected = context.Usage.knownCost(cost('provider_corrected', 3100));
  if (corrected !== `$0.003100 [${e.corrected}]`) throw new Error(corrected);
  const incomplete = context.Usage.knownCost(cost(
    'calculated_from_reported_usage', 3000, 1));
  if (incomplete !== `${e.atLeast} $0.003000 [${e.calculated}]`) {
    throw new Error(incomplete);
  }
  const incompleteZero = context.Usage.knownCost(cost(
    'calculated_from_reported_usage', 0, 1));
  if (incompleteZero !== `${e.atLeast} $0.000000 [${e.calculated}]`
      || incompleteZero.includes(e.zero)) throw new Error(incompleteZero);
  const completeZero = context.Usage.knownCost(cost(
    'calculated_from_reported_usage', 0));
  if (completeZero !== `$0.000000 [${e.zero}]`) throw new Error(completeZero);
  const tokens = context.Usage.tokenText(14, 'defensible_upper_bound');
  if (tokens !== `${e.atLeast} 14 [${e.atLeast}]`) throw new Error(tokens);
  const localizedZeroDisplay = lang === 'es' ? 'cero confirmado' : 'confirmed zero';
  const footer = context.Usage.usageFooterCostText({session_cost_usd: 0,
    session_cost_display: localizedZeroDisplay});
  if (footer !== e.unknown) throw new Error('display text became evidence: ' + footer);
  if (context.Usage.usageFooterCostText({session_cost_usd: 0,
    session_cost_display: localizedZeroDisplay, cost_evidence: 'exact'}) !== '$0.0000') {
    throw new Error('canonical confirmed zero was lost');
  }
}
context.lang = 'es';
const summary = context.Usage.summaryLines({
  contract: 'wp9619.usage-report.v1',
  identity: {query: {scope: 'session'}},
  coverage: {complete: 1, missing: 0, partial: 0},
  summary: {
    context: {occupancy_tokens: 14, occupancy_evidence: 'defensible_upper_bound'},
    known_cost: {amount_micro_usd: 3000, settled_attempts: 1,
      source: 'calculated_from_reported_usage'},
  },
}).join('\n');
if (!summary.includes('Costo conocido: $0.003000 [calculado]')) throw new Error(summary);
if (!summary.includes('Ocupación del contexto: al menos 14 [al menos]')) {
  throw new Error(summary);
}
console.log('canonical EN/ES usage JS rendering OK');
"""
    with tempfile.TemporaryDirectory(
            prefix="wp9619-visual-", dir="/tmp/opencode") as td:
        module = Path(td) / "usage.mjs"
        script = Path(td) / "runner.cjs"
        module.write_text(source, encoding="utf-8")
        script.write_text(runner, encoding="utf-8")
        result = subprocess.run(
            ["node", str(script), str(module),
             str(ROOT / "pedacito/locales/en.json"),
             str(ROOT / "pedacito/locales/es.json")],
            text=True, encoding="utf-8", capture_output=True, timeout=20, check=False)
    assert result.returncode == 0, result.stderr + result.stdout
    assert "canonical EN/ES usage JS rendering OK" in result.stdout
