"""WP-9619 production-path GUI/desktop usage evidence tests."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import billing, session_ctx, usage_reporting as ur  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.gui import core, desktop, jobs  # noqa: E402
from pedacito.gui.routes import sessions as session_routes  # noqa: E402
from pedacito.session_store import SessionStore  # noqa: E402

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
    cfg.api_key = "sk-mock-wp9619-gui-000000000000"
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


def _quote(cfg):
    return billing.quote_attempt(
        cfg,
        payload={"model": cfg.model,
                 "messages": [{"role": "user", "content": "private prompt"}]},
        max_tokens=200,
        wire_model=cfg.model,
    )


def _settle(ledger, cfg, usage=None, *, out_est=0):
    quote = _quote(cfg)
    rid = ledger.reserve(quote)
    ledger.mark_dispatched(rid)
    cost = billing.compute_actual_cost(
        quote, usage or {"prompt_tokens": 500}, out_tokens_est=out_est)
    ledger.settle(rid, cost, seconds=0.1)
    return rid


def _serialized_report(ledger, root_id="task_gui", scope="tree"):
    report = ur.project_usage(
        ledger, ur.UsageQuery(root_task_id=root_id, scope=scope))
    return json.loads(ur.export_usage_json(report))


def test_compact_projection_is_redacted_bounded_and_empty_zero_unknown(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    cfg = _cfg()
    ledger = billing.create_task_ledger("task_gui", workspace_root=root)
    session_ctx.bind_usage_ledger(cfg, ledger, root_task_id="task_gui",
                                  session_id="ses_gui", actor="gui")
    _settle(ledger, cfg, dict(R7_USAGE))
    report = _serialized_report(ledger)
    compact = core.usage_summary_projection(report)
    assert compact["compact"] is True
    assert compact["summary"]["known_cost"]["amount_micro_usd"] == 3000
    assert compact["detail"]["unique_attempt_rows"] == 1
    assert "attempts" not in compact["detail"]
    assert "adjustments" not in compact["detail"]
    assert compact["rule_counters"]["schema"] == "wp9619.rule-counters.v1"
    assert "private prompt" not in json.dumps(compact)
    assert core.usage_summary_projection(compact) == compact

    empty = billing.create_task_ledger("task_empty", workspace_root=root)
    empty_report = _serialized_report(empty, "task_empty")
    empty_compact = core.usage_summary_projection(empty_report)
    fields = core.cost_state_fields(None, cached_report=empty_compact)
    assert fields["session_cost_display"] == "unknown"
    assert "confirmed zero" not in fields["session_cost_display"]


def test_state_poll_uses_only_matching_compact_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(core, "USER_CONFIG", tmp_path / "config.toml")
    state = core.State("gui-tab", load_global_threads=False)
    root = tmp_path / "proj"
    root.mkdir()
    cfg = _cfg()
    ledger = billing.create_task_ledger("task_poll", workspace_root=root)
    session_ctx.bind_usage_ledger(cfg, ledger, root_task_id="task_poll",
                                  session_id="ses_poll")
    _settle(ledger, cfg, dict(R7_USAGE))
    compact = core.usage_summary_projection(_serialized_report(ledger, "task_poll"))
    rec = state.threads[state.thread_id]
    rec["session_store_id"] = "ses_poll"
    with state.lock:
        state.root = root
        state.cfg = cfg
        state._usage_report = compact
        state._usage_report_session_id = "ses_poll"
        state._usage_report_root = str(root)
        state._usage_report_root_task_id = "task_poll"

    def _boom(*args, **kwargs):
        raise AssertionError("state poll scanned/projected a ledger")

    monkeypatch.setattr(ur, "project_usage", _boom)
    monkeypatch.setattr(session_ctx, "resolve_read_only_ledger", _boom)
    first = state.status(lite=True)
    second = state.status(lite=True)
    assert first["usage_evidence"]["summary"]["known_cost"]["amount_micro_usd"] == 3000
    assert second["usage_evidence"]["identity"]["query"]["root_task_id"] == "task_poll"
    assert first["usage_evidence"] is not second["usage_evidence"]
    with state.lock:
        state._usage_report_session_id = "other-session"
    assert state.status(lite=True)["usage_evidence"] is None


def test_uncapped_scope_captures_without_cwd_and_publishes_lineage(
        tmp_path, monkeypatch):
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    user_state = tmp_path / "user-state"
    monkeypatch.setattr("pedacito.instance_paths.user_state_dir", lambda: user_state)
    cfg = _cfg()
    cfg.strict_cost_budget = False
    cfg.max_cost = 0.0
    cfg._session_id = "ses_uncapped"
    job = jobs.Job(1, "ask", "uncapped")
    with jobs._JobBudgetScope(job, cfg, None) as scope:
        assert scope.active is False
        assert scope.mode == "uncapped"
        assert scope.ledger is not None
        assert Path(scope.ledger.ledger_path).is_relative_to(user_state)
        _settle(scope.ledger, cfg, dict(R7_USAGE))
    assert scope.usage_report["coverage"]["complete"] == 1
    row = scope.usage_report["detail"]["attempts"][0]
    assert row["session_id"] == "ses_uncapped"
    assert row["actor"] == "gui"
    assert job._usage_report["compact"] is True
    assert not list(cwd.rglob("*.json"))


def test_detached_scope_cannot_overwrite_new_job_cache(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    state = core.State("gui-tab", load_global_threads=False)
    old = jobs.Job(1, "ask", "old")
    new = jobs.Job(2, "ask", "new")
    old._state = state
    state.job = new
    state.root = root
    state._usage_report = {"compact": True, "identity": {"ledger_revision": 99}}
    state._usage_report_session_id = "ses_new"
    cfg = _cfg()
    cfg._session_id = "ses_old"
    with jobs._JobBudgetScope(old, cfg, root) as scope:
        _settle(scope.ledger, cfg, dict(R7_USAGE))
    assert state._usage_report["identity"]["ledger_revision"] == 99
    assert state._usage_report_session_id == "ses_new"
    assert old._usage_report["compact"] is True


def test_authorized_detail_export_revision_and_foreign_refusal(
        tmp_path, monkeypatch):
    root = tmp_path / "proj"
    root.mkdir()
    cfg = _cfg()
    with SessionStore(root) as store:
        rec = store.create_session(title="usage", mode="gui")
        sid = rec.session_id
        other = store.create_session(title="other", mode="gui").session_id
    ledger = billing.create_task_ledger("task_route", workspace_root=root)
    session_ctx.bind_usage_ledger(cfg, ledger, root_task_id="task_route",
                                  session_id=sid, actor="gui")
    _settle(ledger, cfg, dict(R7_USAGE))
    revision = ledger.ledger_revision()
    state = core.STATE
    with state.lock:
        state.root = root
        state.threads[state.thread_id]["session_store_id"] = sid
    monkeypatch.setattr(session_routes, "_project_root", lambda: root, raising=False)
    monkeypatch.setattr(session_routes, "STATE", state)

    code, payload = session_routes._sessions_route(
        "GET", f"/api/sessions/{sid}/usage",
        {"scope": ["tree"], "tree": ["task_route"], "timezone": ["UTC"]}, None)
    assert code == 200, payload
    assert payload["report"]["summary"]["known_cost"]["amount_micro_usd"] == 3000
    assert "private prompt" not in json.dumps(payload)
    code, exported = session_routes._sessions_route(
        "GET", f"/api/sessions/{sid}/usage/export",
        {"scope": ["tree"], "tree": ["task_route"], "format": ["csv"]}, None)
    assert code == 200, exported
    assert exported["content"].startswith("entry_id,reservation_id")
    assert "3000" in exported["content"]
    assert "private prompt" not in exported["content"]
    assert ledger.ledger_revision() == revision

    code, _payload = session_routes._sessions_usage(other, {"scope": ["session"]})
    assert code == 403
    code, _payload = session_routes._sessions_usage(sid, {"path": ["/etc/passwd"]})
    assert code == 403

    other_cfg = _cfg()
    session_ctx.bind_usage_ledger(other_cfg, ledger, root_task_id="task_route",
                                  session_id=other, actor="gui")
    _settle(ledger, other_cfg, dict(R7_USAGE))
    # Simulate a shared ledger containing a foreign session (the consumer
    # lineage wrapper intentionally keeps its first fallback cfg).
    with ledger._locked_state(mutate=True) as raw:
        raw["entries"][-1]["session_id"] = other
        raw["entries"][-1]["child_id"] = other
    code, payload = session_routes._sessions_usage(sid, {
        "scope": ["tree"], "tree": ["task_route"]})
    assert code == 403, payload
    assert "unauthorized" in payload["detail"]


def test_anonymous_refused_row_allowed_for_session_tree_and_exports_but_foreign_refused(
        tmp_path, monkeypatch):
    root = tmp_path / "proj"
    root.mkdir()
    cfg = _cfg()
    with SessionStore(root) as store:
        sid = store.create_session(title="usage", mode="gui").session_id
        other = store.create_session(title="other", mode="gui").session_id
    ledger = billing.create_task_ledger(sid, workspace_root=root)
    session_ctx.bind_usage_ledger(
        cfg, ledger, root_task_id=sid, session_id=sid,
        campaign_id="camp_same", actor="coordinator")
    _settle(ledger, cfg, dict(R7_USAGE))
    with ledger._locked_state(mutate=True) as raw:
        raw["project_id"] = "proj_same"
        raw["campaign_id"] = "camp_same"
        for entry in raw["entries"]:
            entry["root_task_id"] = sid
            entry["project_id"] = "proj_same"
            entry["campaign_id"] = "camp_same"
        # Anonymous/root-owned pre-dispatch refusal: no session/child id.
        raw["entries"].append({
            "entry_id": "ent_anon_refused",
            "reservation_id": "",
            "attempt_id": "",
            "session_id": None,
            "child_id": "",
            "root_task_id": sid,
            "project_id": "proj_same",
            "campaign_id": "camp_same",
            "status": "refused",
            "actor": None,
            "dispatched": False,
            "wire_posts": 0,
        })
    revision = ledger.ledger_revision()
    state = core.STATE
    with state.lock:
        state.root = root
        state.threads[state.thread_id]["session_store_id"] = sid
    monkeypatch.setattr(session_routes, "_project_root", lambda: root, raising=False)
    monkeypatch.setattr(session_routes, "STATE", state)

    code, session_payload = session_routes._sessions_usage(
        sid, {"scope": ["session"], "timezone": ["UTC"]})
    assert code == 200, session_payload
    session_report = session_payload["report"]
    assert session_report["summary"]["known_cost"]["amount_micro_usd"] == 3000
    assert session_report["coverage"]["dispatched_attempts"] == 1
    assert session_report["coverage"]["pre_dispatch_refusals_excluded"] == 1
    assert all(row.get("entry_id") != "ent_anon_refused"
               for row in session_report["detail"]["attempts"])
    assert "private prompt" not in json.dumps(session_payload)

    code, tree_payload = session_routes._sessions_usage(
        sid, {"scope": ["tree"], "tree": [sid], "timezone": ["UTC"]})
    assert code == 200, tree_payload
    tree_report = tree_payload["report"]
    assert tree_report["summary"]["known_cost"]["amount_micro_usd"] == 3000
    assert tree_report["coverage"]["dispatched_attempts"] == 1
    assert all(row.get("entry_id") != "ent_anon_refused"
               for row in tree_report["detail"]["attempts"])

    for query in (
        {"scope": ["session"], "format": ["json"]},
        {"scope": ["tree"], "tree": [sid], "format": ["json"]},
        {"scope": ["session"], "format": ["csv"]},
        {"scope": ["tree"], "tree": [sid], "format": ["csv"]},
    ):
        code, exported = session_routes._sessions_route(
            "GET", f"/api/sessions/{sid}/usage/export", query, None)
        assert code == 200, (query, exported)
        content = exported["content"]
        if query["format"][0] == "json":
            assert json.loads(content)["summary"]["known_cost"]["amount_micro_usd"] == 3000
        else:
            assert content.startswith("entry_id,reservation_id")
            assert "3000" in content
        assert "private prompt" not in content
        assert "ent_anon_refused" not in content
    assert ledger.ledger_revision() == revision

    # Foreign shared-session rows still fail closed for both scopes.
    other_cfg = _cfg()
    session_ctx.bind_usage_ledger(
        other_cfg, ledger, root_task_id=sid, session_id=other,
        campaign_id="camp_same", actor="gui")
    _settle(ledger, other_cfg, dict(R7_USAGE))
    with ledger._locked_state(mutate=True) as raw:
        raw["entries"][-1]["root_task_id"] = sid
        raw["entries"][-1]["project_id"] = "proj_same"
        raw["entries"][-1]["campaign_id"] = "camp_same"
        raw["entries"][-1]["session_id"] = other
        raw["entries"][-1]["child_id"] = other
    for query in ({"scope": ["session"]}, {"scope": ["tree"], "tree": [sid]}):
        code, payload = session_routes._sessions_usage(sid, query)
        assert code == 403, (query, payload)
        assert "unauthorized" in payload["detail"]


def test_real_javascript_projection_labels_detail_and_keyboard_controls():
    source = (ROOT / "pedacito/gui/static/views/usage.js").read_text(encoding="utf-8")
    source = source.replace(
        "import { html, useEffect, useState } from '../vendor.js';",
        "const html = (strings, ...values) => ({strings, values});"
        "const useState = (value) => [value, () => {}];"
        "const useEffect = () => {};")
    source = source.replace(
        "import { PDC } from '../app.js';", "const PDC = globalThis.PDC;")
    source = source.replace("export {", "globalThis.Usage = {")
    fixture = {
        "contract": ur.CONTRACT,
        "schema_version": 1,
        "identity": {"ledger_revision": 7, "freshness": "fresh",
                     "query": {"scope": "tree", "root_task_id": "task_js"},
                     "timezone_reporting": "UTC"},
        "coverage": {"dispatched_attempts": 2, "complete": 1, "partial": 1,
                     "missing": 0, "pre_dispatch_refusals_excluded": 0},
        "summary": {
            "context": {"occupancy_tokens": None, "occupancy_evidence": "unknown"},
            "cumulative": {"prompt_tokens": 1500, "completion_tokens": 200,
                           "cached_tokens": 400, "cache_write_tokens": 0,
                           "evidence": "unknown"},
            "known_cost": {"amount_micro_usd": 3000, "settled_attempts": 1,
                           "source": "calculated_from_reported_usage"},
            "pending_maximum_liability": {"amount_micro_usd": 5000},
            "missing_receipts": 1,
            "provisional": {"partial_usage_attempts": 1},
            "flat_rate_quota": {"calls": 0, "tokens": 0},
            "local_usage": {"calls": 0, "seconds": None},
            "protected_allocations": {},
        },
        "detail": {
            "corrections": 1,
            "unattributed": [],
            "attempts": [{
                "entry_id": "ent_js", "attempt_id": "att_js",
                "session_id": "ses_js", "root_task_id": "task_js",
                "parent_task_id": "", "role": "worker", "status": "settled",
                "billing_mode": "metered_api", "usage_status": "partial",
                "token_evidence": "estimated",
                "tokens": {"prompt": 500, "completion": 0},
                "cost": {"actual_micro_usd": None,
                         "retained_liability_micro_usd": 5000,
                         "amount_source": "pending"},
                "missing_usage_components": ["completion_tokens"],
                "corrections": ["provider-stmt"],
            }],
            "adjustments": [{"adjustment_id": "adj_js"}],
            "rollups": {"by_session": {}, "by_root": {}},
        },
        "headroom": {"status": "uncapped", "amount_micro_usd": None,
                     "protected_allocations": {}},
        "statement_comparison": {"matched": [], "differing": [],
                                 "unmatched_ledger": [], "account_only": []},
        "warnings": [],
    }
    script = r"""
const fs = require('fs');
const vm = require('vm');
const context = {
  console,
  PDC: {
    t: (key, vars, fallback) => fallback || key,
    fmtInt: (value) => String(Number(value || 0)),
    h: (tag, props, ...children) => ({tag, props, children}),
    api: () => Promise.resolve({ok: false, detail: 'not used'}),
  },
  Blob: function () {}, URL: {}, document: undefined, setTimeout,
};
vm.createContext(context);
vm.runInContext(fs.readFileSync(process.argv[2], 'utf8'), context);
const report = JSON.parse(fs.readFileSync(process.argv[3], 'utf8'));
const summary = context.Usage.summaryLines(report).join('\n');
const detail = context.Usage.detailLines(report).join('\n');
const text = summary + '\n' + detail;
for (const label of ['unknown', 'at least', 'provisional', 'pending',
  'calculated', 'reported', 'invoice-matched', 'flat-rate', 'local',
  'confirmed zero', 'legacy/unverified']) {
  if (!text.includes(label)) throw new Error('missing label ' + label);
}
if (!summary.includes('$0.003000')) throw new Error(summary);
if (!detail.includes('ent_js') || !detail.includes('completion_tokens')) {
  throw new Error(detail);
}
if (context.Usage.knownCost({summary: {known_cost: {amount_micro_usd: 0,
  settled_attempts: 0}}, coverage: {dispatched_attempts: 0}}) !== 'unknown') {
  throw new Error('empty report became confirmed zero');
}
if (context.Usage.moneyMicro(3000) !== '$0.003000') throw new Error('micro formatting');
if (context.Usage.usageFooterCostText({session_cost_usd: 1.2345,
  session_cost_display: 'unknown'}) !== '$1.2345') {
  throw new Error('compact legacy footer regression');
}
if (context.Usage.usageFooterCostText({session_cost_usd: 0,
  session_cost_display: 'unknown'}) !== 'unknown') {
  throw new Error('compact empty footer became zero');
}
const component = context.Usage.UsageEvidence({report, sessionId: 'ses_js', compact: true});
const rendered = JSON.stringify(component);
for (const label of ['Detail', 'Refresh', 'JSON', 'CSV', 'aria-expanded']) {
  if (!rendered.includes(label)) throw new Error('missing control ' + label);
}
console.log('usage JS projection OK');
"""
    # Use temporary files outside the repository for the real module + fixture.
    import tempfile
    with tempfile.TemporaryDirectory(prefix="wp9619-gui-", dir="/tmp/opencode") as td:
        module = Path(td) / "usage.mjs"
        payload = Path(td) / "report.json"
        runner = Path(td) / "runner.cjs"
        module.write_text(source, encoding="utf-8")
        payload.write_text(json.dumps(fixture), encoding="utf-8")
        runner.write_text(script, encoding="utf-8")
        result = subprocess.run(
            ["node", str(runner), str(module), str(payload)],
            text=True, encoding="utf-8", capture_output=True, timeout=20, check=False)
    assert result.returncode == 0, result.stderr + result.stdout
    assert "usage JS projection OK" in result.stdout
    assert "innerHTML" not in source


def test_desktop_loads_same_browser_projection(monkeypatch):
    seen = {}

    def _fake_native(server, url, *, debug=False, icon_path=None):
        seen["url"] = url
        return {"ok": True, "url": url}

    monkeypatch.setattr(desktop, "_run_native_shell", _fake_native)
    result = desktop.launch(object(), "http://127.0.0.1:8765/")
    assert result["ok"] is True
    assert seen["url"] == "http://127.0.0.1:8765/"
    plan = (ROOT / "pedacito/gui/static/views/plan.js").read_text(encoding="utf-8")
    sw = (ROOT / "pedacito/gui/static/sw.js").read_text(encoding="utf-8")
    assert "./usage.js" in plan
    assert "/static/views/usage.js" in sw
    styles = (ROOT / "pedacito/gui/static/styles/components.css").read_text(encoding="utf-8")
    assert ".usage-evidence" in styles
    assert "prefers-contrast" in styles


def test_carried_new_project_thread_links_own_usage_ledger(tmp_path, monkeypatch):
    """FUNC-4: carrying a creation turn into a new project must link a fresh
    SessionStore session there, so its usage-ledger request authorizes (200)
    instead of 404ing against the previous project's session identity."""
    old_root = tmp_path / "old"
    old_root.mkdir()
    new_root = tmp_path / "new"
    new_root.mkdir()
    state = core.State("gui-tab", load_global_threads=False)
    state.set_root(old_root)
    old_msg = state.add_message("user", "build turn")
    old_sid = str(state.threads[state.thread_id].get("session_store_id") or "")
    assert old_sid and old_msg.get("session_store_id") == old_sid
    transcript = state.messages_snapshot()

    state.set_root(new_root)
    state.carry_transcript(transcript, title="new project")
    rec = state.threads[state.thread_id]
    new_sid = str(rec.get("session_store_id") or "")
    assert new_sid and new_sid != old_sid
    carried = [m for m in state.messages_snapshot() if m.get("text") == "build turn"]
    assert carried and carried[0].get("turn_id")
    assert carried[0].get("session_store_id") == new_sid

    cfg = _cfg()
    ledger = billing.create_task_ledger("task_carry", workspace_root=new_root)
    session_ctx.bind_usage_ledger(cfg, ledger, root_task_id="task_carry",
                                  session_id=new_sid, actor="gui")
    _settle(ledger, cfg, dict(R7_USAGE))
    with state.lock:
        state.root = new_root
        state.cfg = cfg
    route_globals = session_routes._sessions_usage.__globals__
    monkeypatch.setitem(route_globals, "_project_root", lambda: new_root)
    monkeypatch.setitem(route_globals, "STATE", state)
    monkeypatch.setattr(session_routes, "_project_root", lambda: new_root,
                        raising=False)
    monkeypatch.setattr(session_routes, "STATE", state)
    code, payload = session_routes._sessions_usage(new_sid, {
        "scope": ["tree"], "tree": ["task_carry"], "timezone": ["UTC"]})
    assert code == 200, payload
    assert payload["report"]["summary"]["known_cost"]["amount_micro_usd"] == 3000
