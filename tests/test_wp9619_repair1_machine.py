"""WP-9619 P0 Repair 1: machine/campaign consumer regressions (F03/F08/F09/F12/F13)."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import (  # noqa: E402
    billing, campaign_cockpit as cockpit, daemon, rpc, session_ctx,
)
from pedacito import usage_reporting as ur  # noqa: E402
from pedacito.cli import cmd_state, dispatch  # noqa: E402
from pedacito.config import Config  # noqa: E402


def _cfg(**kw) -> Config:
    cfg = Config()
    cfg.base_url = "http://127.0.0.1:9999/v1"
    cfg.provider = "openai"
    cfg.model = "gpt-mock"
    cfg.tier = "hosted"
    cfg.active_tier = "hosted"
    cfg.active_profile = "mock"
    cfg.api_key = "sk-mock-wp9619-r1m-000000000000"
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
    for key, val in kw.items():
        setattr(cfg, key, val)
    return cfg


def _quote(cfg, **kw):
    kw.setdefault("max_tokens", 200)
    return billing.quote_attempt(
        cfg,
        payload={"model": cfg.model,
                 "messages": [{"role": "user", "content": "hi"}]},
        wire_model=cfg.model, **kw)


_R7_USAGE = {
    "prompt_tokens": 1000, "completion_tokens": 200,
    "cached_tokens": 400, "reasoning_tokens": 80, "total_tokens": 1200,
}


def _settle(ledger, cfg, *, usage=None, now=None, **quote_kw):
    q = _quote(cfg, **quote_kw)
    rid = ledger.reserve(q, now=now)
    ledger.mark_dispatched(rid, now=now)
    cost = billing.compute_actual_cost(q, usage or _R7_USAGE)
    ledger.settle(rid, cost, seconds=0.1, now=now)
    return rid, q, cost


def _settle_ambiguous(ledger, cfg, *, now=None, **quote_kw):
    q = _quote(cfg, **quote_kw)
    rid = ledger.reserve(q, now=now)
    ledger.mark_dispatched(rid, now=now)
    ledger.retain_ambiguous(rid, reason="dropped after accept", now=now)
    return rid, q


# ------------------------------------------------------------------ F03


def test_f03_consumer_read_only_ledger_preserves_corrupt_and_refuses_mutation(
        tmp_path):
    root = tmp_path / "proj"
    billing_dir = root / ".pedacito" / "billing"
    billing_dir.mkdir(parents=True)
    corrupt = billing_dir / "task_corrupt.json"
    corrupt.write_text("{not valid json!!!", encoding="utf-8")

    view = session_ctx.read_only_ledger(corrupt)
    assert view.read_only is True
    assert view.state_integrity == "corrupt"
    resolved = session_ctx.resolve_read_only_ledger(
        root, root_task_id="task_corrupt")
    assert resolved.read_only is True
    assert resolved.state_integrity == "corrupt"

    rep = ur.project_usage(view, ur.UsageQuery())
    assert rep["identity"]["freshness"] == "corrupt"
    assert rep["summary"]["known_cost"]["amount_micro_usd"] is None
    assert rep["warnings"]
    assert rep["headroom"]["status"] == "unavailable"
    spend = ur.rule_counters(rep)["counters"]["cumulative_settled_spend"]
    assert spend["evidence"] == "unknown"
    assert "corrupt_ledger" in spend["blocking_reasons"]

    with pytest.raises(billing.BillingError):
        view.reserve(_quote(_cfg()))
    with pytest.raises(billing.BillingError):
        resolved.apply_receipt_correction({
            "source_id": "s1", "sequence": 1, "version": 1,
            "reservation_id": "r1", "actual_micro_usd": 1})
    assert corrupt.read_text(encoding="utf-8") == "{not valid json!!!"


# ------------------------------------------------------------------ F08 daemon


def _owner_sibling_ledger(root: Path):
    cfg = _cfg()
    led = billing.create_task_ledger(
        "task_owner", workspace_root=root, strict=False)
    session_ctx.bind_usage_ledger(
        cfg, led, root_task_id="task_owner", session_id="ses_owner",
        campaign_id="camp_owner", actor="owner", role="coordinator")
    _settle(
        led, cfg, session_id="ses_owner", root_task_id="task_owner",
        project_id="proj_owner", campaign_id="camp_owner",
        actor="sk-daemonsecret999999",
        upstream="https://user:pass@host.example/v1")
    _settle(
        led, cfg, session_id="ses_sibling", root_task_id="sess_2_only",
        project_id="proj_other", campaign_id="camp_other",
        actor="sibling", upstream="https://user:pass@host.example/v1")
    # A sibling project's separate ledger must never be reachable through
    # the daemon session route either.
    other = billing.create_task_ledger(
        "task_other", workspace_root=root, strict=False)
    session_ctx.bind_usage_ledger(
        other and cfg, other, root_task_id="task_other",
        session_id="ses_other", campaign_id="camp_other",
        actor="other", role="worker")
    _settle(other, cfg, session_id="ses_other", root_task_id="task_other",
            project_id="proj_other", campaign_id="camp_other", actor="other")
    return cfg, led


def test_f08_daemon_usage_get_path_bypass_redaction_and_scope_authorization(
        tmp_path):
    cfg, ledger = _owner_sibling_ledger(tmp_path)
    ctx = session_ctx.SessionContext(
        session_id="ses_owner", root=tmp_path, cfg=cfg, mode="daemon")
    ws = daemon.WorkspaceSession(
        ctx=ctx, project_root=tmp_path,
        usage_ledger_path=str(ledger.ledger_path),
        usage_root_task_id="task_owner")
    server = object.__new__(daemon.DaemonServer)

    # GET path injection is rejected (not silently ignored).
    for key in ("ledger_path", "path", "receipt_path"):
        status, payload = server._session_usage(
            ws, query={key: ["/etc/passwd"], "scope": ["session"]})
        assert status == 403, (key, payload)
        assert "not authorized" in payload["error"]

    # Default session scope only returns the authorized session and redacts
    # secrets and private paths in the response.
    status, payload = server._session_usage(ws, query={"scope": ["session"]})
    assert status == 200, payload
    assert payload["detail"]["attempts"]
    assert {r["session_id"] for r in payload["detail"]["attempts"]} == {
        "ses_owner"}
    raw = json.dumps(payload)
    assert "sk-daemonsecret999999" not in raw
    assert "user:pass" not in raw

    # Sibling tree/project/campaign scopes are refused.
    status, payload = server._session_usage(
        ws, query={"scope": ["tree"], "root_task_id": ["sess_2_only"]})
    assert status == 403 and "not authorized" in payload["error"]
    status, payload = server._session_usage(
        ws, query={"scope": ["project"], "project_id": ["proj_other"]})
    assert status == 403 and "not authorized" in payload["error"]
    status, payload = server._session_usage(
        ws, query={"scope": ["campaign"], "campaign_id": ["camp_other"]})
    assert status == 403 and "not authorized" in payload["error"]
    # Own project scope is allowed but shared-ledger day/project rows from a
    # sibling owner are never leaked without authorization.
    status, payload = server._session_usage(
        ws, query={"scope": ["project"], "project_id": ["proj_owner"]})
    assert status == 200, payload
    assert {r["session_id"] for r in payload["detail"]["attempts"]} == {
        "ses_owner"}
    status, payload = server._session_usage(
        ws, query={"scope": ["day"], "day": ["2024-01-01"]})
    assert status in (200, 403)
    if status == 200:
        raw = json.dumps(payload)
        assert "ses_sibling" not in raw and "sk-daemonsecret999999" not in raw


# ------------------------------------------------------------------ F08 RPC


def _rpc_server():
    return rpc.RpcServer(
        run=lambda *a, **k: None, explain=lambda q: q,
        status=lambda: {"profile": "mock"}, switch=lambda ref, kind: ref)


def test_f08_rpc_usage_session_tree_project_authorization_and_redaction(
        tmp_path):
    cfg, ledger = _owner_sibling_ledger(tmp_path)
    cfg._session_id = "ses_owner"
    session_ctx.apply_usage_lineage(
        cfg, root_task_id="task_owner", session_id="ses_owner",
        campaign_id="camp_owner")
    token = rpc.bind_run_context(cfg=cfg, root=tmp_path,
                                 args=SimpleNamespace(cmd="rpc"))
    try:
        srv = _rpc_server()
        frame = srv.dispatch({"id": 1, "method": "usage",
                              "params": {"scope": "session"}})
        assert frame["ok"] is True, frame
        result = frame["result"]
        assert {r["session_id"] for r in result["detail"]["attempts"]} == {
            "ses_owner"}
        raw = json.dumps(result)
        assert "sk-daemonsecret999999" not in raw
        assert "user:pass" not in raw

        sibling = srv.dispatch({"id": 2, "method": "usage",
                                "params": {"session_id": "ses_sibling"}})
        assert sibling["ok"] is False and "not authorized" in sibling["error"]
        tree = srv.dispatch({"id": 3, "method": "usage",
                             "params": {"scope": "tree",
                                        "root_task_id": "sess_2_only"}})
        assert tree["ok"] is False and "not authorized" in tree["error"]
        proj = srv.dispatch({"id": 4, "method": "usage",
                             "params": {"scope": "project",
                                        "project_id": "proj_other"}})
        assert proj["ok"] is False and "not authorized" in proj["error"]
        # A project scope over a shared ledger containing sibling rows is
        # refused rather than leaking them.
        share = srv.dispatch({"id": 5, "method": "usage",
                              "params": {"scope": "project"}})
        assert share["ok"] is False and "not authorized" in share["error"]
    finally:
        rpc.reset_run_context(token)


# ------------------------------------------------------------------ F08 CLI legacy


def test_f08_cli_legacy_receipt_redacted_and_compatible(
        tmp_path, capsys):
    root = tmp_path / "proj"
    receipts = root / ".pedacito" / "receipts"
    receipts.mkdir(parents=True)
    receipt = {
        "root_task_id": "legacy_task",
        "entries": [{
            "entry_id": "ent_legacy",
            "status": "settled",
            "actual_usd": 0.25,
            "actual_micro_usd": 250000,
            "prompt_tokens": 10,
            "completion_tokens": 5,
            "usage_reported": True,
            "actor": "sk-legacysecret123456",
            "project_id": "/home/alice/private/repo",
            "upstream": "https://user:pass@host.example/v1",
        }],
        "totals": {"metered_api_usd": 0.25},
        "private_notes": "/home/alice/private/repo secret sk-other123456789",
    }
    path = receipts / "legacy_task.json"
    path.write_text(json.dumps(receipt), encoding="utf-8")
    code = dispatch.main([
        "usage", "--root", str(root), "--legacy-receipt", str(path),
        "--json"])
    out, err = capsys.readouterr()
    assert code == 0, err
    view = json.loads(out)
    assert view["source"] == "legacy_receipt"
    assert view["contract"].endswith("+legacy")
    assert view["attempts"][0]["token_evidence"] == "legacy_unverified"
    assert view["attempts"][0]["money_evidence"] is None
    assert "sk-legacysecret123456" not in out
    assert "/home/alice/private/repo" not in out
    assert "user:pass" not in out or "[redacted-url]" in out
    assert "private_notes" not in out


# ------------------------------------------------------------------ F09


def test_f09_campaign_usage_report_keeps_campaign_and_tree_filters(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    cfg = _cfg()
    led = billing.create_task_ledger(
        "camp_a", workspace_root=root, strict=False)
    session_ctx.bind_usage_ledger(
        cfg, led, root_task_id="camp_a", campaign_id="camp_a",
        session_id="ses_camp_a", actor="campaign", role="coordinator")
    for cid, camp, sid, child, parent, attempt in [
        ("camp_a", "camp_a", "ses_camp_a", "", "", 1),
        ("camp_a", "camp_a", "ses_a_child", "child-1", "WP-1", 1),
        ("camp_a", "camp_a", "ses_a_retry", "WP-1", "camp_a", 2),
        ("camp_other", "camp_other", "ses_camp_other", "", "", 1),
        ("camp_other", "camp_other", "ses_other_child", "child-x",
         "camp_other", 1),
    ]:
        _settle(
            led, cfg, root_task_id=cid, campaign_id=camp, session_id=sid,
            child_id=child, parent_task_id=parent, actor="campaign",
            role="coordinator" if not child else "worker",
            retry_of=(child if attempt > 1 else ""),
            attempt_index=attempt)

    for scope in ("tree", "campaign"):
        report = cockpit.campaign_usage_report(
            root, "camp_a", scope=scope)
        attempts = report["detail"]["attempts"]
        assert attempts, (scope, report)
        assert {r["campaign_id"] for r in attempts} == {"camp_a"}, scope
        assert all(r["root_task_id"] != "camp_other" for r in attempts)
        assert all(r["session_id"] != "ses_camp_other" for r in attempts)
        assert all(r["session_id"] != "ses_other_child" for r in attempts)
        assert report["summary"]["known_cost"]["amount_micro_usd"] == 3 * 3000


# ------------------------------------------------------------------ F12


def _run_usage(root, *argv):
    from io import StringIO
    from contextlib import redirect_stderr, redirect_stdout
    out, err = StringIO(), StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = dispatch.main(["usage", "--root", str(root), *argv])
    return code, out.getvalue(), err.getvalue()


def test_f12_cli_known_cost_labels_and_provider_corrected(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    cfg = _cfg()
    led = billing.create_task_ledger(
        "task_f12", workspace_root=root, strict=False)
    session_ctx.bind_usage_ledger(
        cfg, led, root_task_id="task_f12", session_id="ses_f12",
        actor="worker", role="worker")
    # Settled exact-zero attempt + a missing receipt.
    _settle(led, cfg, usage={"prompt_tokens": 0, "completion_tokens": 0},
            session_id="ses_f12", root_task_id="task_f12",
            attempt_index=1)
    _settle_ambiguous(led, cfg, session_id="ses_f12",
                      root_task_id="task_f12", attempt_index=2)
    code, out, err = _run_usage(
        root, "--tree", "task_f12", "--timezone", "UTC")
    assert code == 0, err
    cost_line = [ln for ln in out.splitlines() if "Known cost:" in ln][0]
    assert "$0.000000 [confirmed zero]" not in cost_line
    assert "confirmed zero" not in cost_line
    assert "at least" in cost_line
    assert "[reported]" not in cost_line
    assert "reported" not in cost_line

    # Settled nonzero + missing receipt still requires at-least semantics.
    root2 = tmp_path / "proj2"
    root2.mkdir()
    cfg2 = _cfg()
    led2 = billing.create_task_ledger(
        "task_f12b", workspace_root=root2, strict=False)
    session_ctx.bind_usage_ledger(
        cfg2, led2, root_task_id="task_f12b", session_id="ses_f12b",
        actor="worker", role="worker")
    rid, _q, _c = _settle(
        led2, cfg2, session_id="ses_f12b", root_task_id="task_f12b",
        attempt_index=1)
    _settle_ambiguous(led2, cfg2, session_id="ses_f12b",
                      root_task_id="task_f12b", attempt_index=2)
    code, out, err = _run_usage(
        root2, "--tree", "task_f12b", "--timezone", "UTC")
    assert code == 0, err
    cost_line = [ln for ln in out.splitlines() if "Known cost:" in ln][0]
    assert "$0.003000 [calculated]" in cost_line
    assert "at least" in cost_line
    assert "[reported]" not in cost_line

    # Provider correction amount_source has a CLI label and is never unknown.
    led2.apply_receipt_correction({
        "source_id": "stmt_1", "sequence": 1, "version": 1,
        "reservation_id": rid, "actual_micro_usd": 3100})
    assert cmd_state._usage_amount_source_label("provider_corrected") == \
        "provider-corrected"
    code, out, err = _run_usage(
        root2, "--tree", "task_f12b", "--timezone", "UTC")
    assert code == 0, err
    assert "provider-corrected" in out
    assert "[provider_reported]" not in out

    # Fully complete settled zero remains a true confirmed zero.
    root3 = tmp_path / "proj3"
    root3.mkdir()
    cfg3 = _cfg()
    led3 = billing.create_task_ledger(
        "task_f12c", workspace_root=root3, strict=False)
    session_ctx.bind_usage_ledger(
        cfg3, led3, root_task_id="task_f12c", session_id="ses_f12c",
        actor="worker", role="worker")
    _settle(led3, cfg3, usage={"prompt_tokens": 0, "completion_tokens": 0},
            session_id="ses_f12c", root_task_id="task_f12c")
    code, out, err = _run_usage(
        root3, "--tree", "task_f12c", "--timezone", "UTC")
    assert code == 0, err
    cost_line = [ln for ln in out.splitlines() if "Known cost:" in ln][0]
    assert "$0.000000 [confirmed zero]" in cost_line


# ------------------------------------------------------------------ F13


def test_f13_cli_project_and_day_aggregate_all_authorized_ledgers(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    cfg = _cfg()
    day1 = 1704067200.0  # 2024-01-01 UTC
    day2 = 1704153600.0  # 2024-01-02 UTC
    led_a = billing.create_task_ledger(
        "task_a", workspace_root=root, strict=False)
    session_ctx.bind_usage_ledger(
        cfg, led_a, root_task_id="task_a", session_id="ses_a",
        actor="a", role="worker")
    _settle(led_a, cfg, now=day1, session_id="ses_a",
            root_task_id="task_a", actor="a", role="worker")
    led_b = billing.create_task_ledger(
        "task_b", workspace_root=root, strict=False)
    session_ctx.bind_usage_ledger(
        cfg, led_b, root_task_id="task_b", session_id="ses_b",
        actor="b", role="worker")
    _settle(led_b, cfg, now=day2, session_id="ses_b",
            root_task_id="task_b", actor="b", role="worker")

    code, out, err = _run_usage(
        root, "--scope", "project", "--timezone", "UTC", "--json",
        "--breakdown", "session")
    assert code == 0, err
    report = json.loads(out)
    assert len(report["detail"]["attempts"]) == 2
    assert {r["session_id"] for r in report["detail"]["attempts"]} == {
        "ses_a", "ses_b"}
    assert report["summary"]["known_cost"]["amount_micro_usd"] == 6000
    assert report["rule_counters"]["counters"][
        "cumulative_settled_spend"]["value_micro_usd"] == 6000
    assert report["detail"]["rollups"]["by_session"]["ses_a"][
        "settled_micro_usd"] == 3000
    assert report["detail"]["rollups"]["by_session"]["ses_b"][
        "settled_micro_usd"] == 3000
    assert report["identity"]["timezone_reporting"] == "UTC"
    assert "headroom" in report

    code, out, err = _run_usage(
        root, "--scope", "day", "--day", "2024-01-01", "--timezone", "UTC",
        "--json", "--breakdown", "session")
    assert code == 0, err
    day_report = json.loads(out)
    assert [r["session_id"] for r in day_report["detail"]["attempts"]] == [
        "ses_a"]
    assert day_report["summary"]["known_cost"]["amount_micro_usd"] == 3000
    assert day_report["rule_counters"]["counters"][
        "cumulative_settled_spend"]["value_micro_usd"] == 3000

    # Session/tree keep single-ledger behavior.
    code, out, err = _run_usage(
        root, "--tree", "task_a", "--json")
    assert code == 0, err
    tree_report = json.loads(out)
    assert [r["session_id"] for r in tree_report["detail"]["attempts"]] == [
        "ses_a"]
    assert tree_report["summary"]["known_cost"]["amount_micro_usd"] == 3000
