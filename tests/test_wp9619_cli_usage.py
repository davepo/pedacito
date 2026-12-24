"""WP-9619 P0 CLI integration: read-only usage command and legacy compatibility."""
from __future__ import annotations

import json
import sys
from types import SimpleNamespace
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import billing, session_ctx  # noqa: E402
from pedacito.cli import dispatch  # noqa: E402
from pedacito.cli import cmd_run, formatters  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito import usage_reporting as ur  # noqa: E402


def _cfg() -> Config:
    cfg = Config()
    cfg.base_url = "http://127.0.0.1:9999/v1"
    cfg.provider = "openai"
    cfg.model = "gpt-mock"
    cfg.tier = "hosted"
    cfg.active_tier = "hosted"
    cfg.active_profile = "mock"
    cfg.api_key = "sk-mock-wp9619-cli-000000000000"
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


def _quote(cfg, **kw):
    return billing.quote_attempt(
        cfg,
        payload={"model": cfg.model,
                 "messages": [{"role": "user", "content": "hi"}]},
        max_tokens=200, wire_model=cfg.model, **kw)


def _settled(ledger, cfg, usage, **qkw):
    q = _quote(cfg, **qkw)
    rid = ledger.reserve(q)
    ledger.mark_dispatched(rid)
    cost = billing.compute_actual_cost(q, usage)
    ledger.settle(rid, cost, seconds=0.1)
    return rid, q, cost


@pytest.fixture()
def usage_env(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    cfg = _cfg()
    ledger = billing.create_task_ledger(
        "task_cli_usage", workspace_root=root, strict=False)
    session_ctx.bind_usage_ledger(
        cfg, ledger, root_task_id="task_cli_usage",
        session_id="ses_cli_1", campaign_id="camp_cli_1",
        actor="cli-test", role="worker")
    # R7 fixture: 1000 in (400 cached), 200 out (80 reasoning) -> $0.003.
    _settled(ledger, cfg, {
        "prompt_tokens": 1000, "completion_tokens": 200,
        "cached_tokens": 400, "reasoning_tokens": 80,
        "total_tokens": 1200})
    # Partial usage is retained conservatively, never confirmed zero.
    q = _quote(cfg)
    rid = ledger.reserve(q)
    ledger.mark_dispatched(rid)
    partial = billing.compute_actual_cost(q, {"prompt_tokens": 500},
                                          out_tokens_est=100)
    ledger.settle(rid, partial, seconds=0.1)
    return root, cfg, ledger


def _run(capsys, argv):
    code = dispatch.main(argv)
    out, err = capsys.readouterr()
    return code, out, err


def test_usage_command_json_csv_human_and_no_model_init(
        usage_env, capsys, monkeypatch):
    root, cfg, ledger = usage_env
    rev = ledger.ledger_revision()
    # Report-only commands must never load config or construct a model client.
    def _boom(*a, **k):
        raise AssertionError("report-only usage command initialized a model/config")
    monkeypatch.setattr(dispatch, "_config", _boom)
    monkeypatch.setattr(dispatch, "LLMClient", _boom, raising=False)

    code, out, err = _run(capsys, [
        "usage", "--root", str(root), "--tree", "task_cli_usage",
        "--json", "--timezone", "UTC"])
    assert code == 0, err
    report = json.loads(out)
    assert report["contract"] == ur.CONTRACT
    assert report["schema_version"] == 1
    assert report["coverage"]["dispatched_attempts"] == 2
    assert report["coverage"]["complete"] == 1
    assert report["coverage"]["partial"] == 1
    assert report["summary"]["known_cost"]["amount_micro_usd"] == 3000
    rows = report["detail"]["attempts"]
    assert len(rows) == 2
    assert {r["session_id"] for r in rows} == {"ses_cli_1"}
    assert {r["campaign_id"] for r in rows} == {"camp_cli_1"}
    assert ledger.ledger_revision() == rev
    assert '"hi"' not in out

    code, out, err = _run(capsys, [
        "usage", "--root", str(root), "--tree", "task_cli_usage", "--csv"])
    assert code == 0, err
    lines = out.splitlines()
    assert lines[0].startswith("entry_id,reservation_id")
    assert len(lines) == 3
    assert "3000" in lines[1]

    code, out, err = _run(capsys, [
        "usage", "--root", str(root), "--tree", "task_cli_usage",
        "--scope", "tree", "--timezone", "America/New_York",
        "--breakdown", "provider,role,day"])
    assert code == 0, err
    assert "Usage report [wp9619.usage-report.v1]" in out
    assert "$0.003000 [calculated]" in out
    assert "provisional" in out
    assert "by_provider:" in out and "by_role:" in out and "by_day:" in out
    assert ledger.ledger_revision() == rev


def test_usage_command_day_timezone_filter(usage_env, capsys):
    root, cfg, ledger = usage_env
    code, out, err = _run(capsys, [
        "usage", "--root", str(root), "--tree", "task_cli_usage",
        "--day", "1999-01-01", "--timezone", "UTC", "--json"])
    assert code == 0, err
    report = json.loads(out)
    assert report["detail"]["attempts"] == []
    assert report["coverage"]["dispatched_attempts"] == 0


def test_usage_command_rejects_invalid_scope_timezone_and_unsafe_ids(
        usage_env, capsys):
    root, _cfg_obj, _ledger = usage_env
    for argv in (
        ["usage", "--root", str(root), "--tree", "task_cli_usage",
         "--timezone", "Not/AZone"],
        ["usage", "--root", str(root), "--session", "../escape"],
        ["usage", "--root", str(root), "--tree", "does-not-exist"],
    ):
        code, out, err = _run(capsys, argv)
        assert code == 2, (argv, out, err)
        assert out == ""
    with pytest.raises(SystemExit) as exc:
        _run(capsys, ["usage", "--root", str(root), "--scope", "nonsense"])
    assert exc.value.code == 2
    capsys.readouterr()


def test_usage_legacy_receipt_view_compatible_and_confined(
        usage_env, capsys, tmp_path):
    root, _cfg_obj, _ledger = usage_env
    receipts = root / ".pedacito" / "receipts"
    receipts.mkdir(parents=True, exist_ok=True)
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
        }],
        "totals": {"metered_api_usd": 0.25},
    }
    path = receipts / "legacy_task.json"
    path.write_text(json.dumps(receipt), encoding="utf-8")
    code, out, err = _run(capsys, [
        "usage", "--root", str(root), "--legacy-receipt", str(path),
        "--json"])
    assert code == 0, err
    view = json.loads(out)
    assert view["source"] == "legacy_receipt"
    assert view["contract"].endswith("+legacy")
    assert view["attempts"][0]["token_evidence"] == "legacy_unverified"
    assert view["attempts"][0]["money_evidence"] is None
    # A path outside the authorized receipts dir is refused without leaking.
    outside = tmp_path / "outside.json"
    outside.write_text(json.dumps(receipt), encoding="utf-8")
    code, out, err = _run(capsys, [
        "usage", "--root", str(root), "--legacy-receipt", str(outside),
        "--json"])
    assert code == 2
    assert out == ""
    assert "authorized" in err.lower()


def test_usage_completion_wiring_preserves_legacy_fields_and_labels(
        usage_env, capsys):
    root, cfg, ledger = usage_env
    cfg.max_cost = 1.0
    cfg._billing_ledger = ledger
    scope = cmd_run._BudgetScope(
        SimpleNamespace(receipt=None), cfg, root, "ask").enter()
    try:
        payload = cmd_run._attach_budget_json_fields(
            {"ok": True, "reply": "ok"}, scope, cfg)
        assert payload["budget_mode"] == "advisory"
        assert "cost_totals" in payload
        ev = payload["usage_evidence"]
        assert ev["contract"] == ur.CONTRACT
        assert ev["coverage"]["complete"] == 1
        assert ev["rule_counters"]["schema"] == "wp9619.rule-counters.v1"
        # Existing budget/receipt fields stay present.
        assert "budget" in payload and "receipt_path" in payload
    finally:
        scope.close()
    # _usage_line preserves the legacy cache line and never prints unknown as $0.
    legacy = {"calls": 2, "completion_tokens": 10, "prompt_tokens": 100,
              "cached_tokens": 30, "cache_write_tokens": 40, "cost": 0.0,
              "seconds": 1.0}
    line = formatters._usage_line(type("C", (), {"stats": legacy})())
    assert "cache hit 30%" in line and "40 written to cache" in line
    unknown = dict(legacy, cost=0.0, usage_missing_calls=1)
    assert "cost unknown" in formatters._usage_line(
        type("C", (), {"stats": unknown})())
    confirmed = dict(legacy, cost=0.0, usage_complete_calls=1)
    assert "confirmed zero" in formatters._usage_line(
        type("C", (), {"stats": confirmed})())


def test_usage_view_refresh_export_issue_zero_additional_inference(tmp_path,
                                                                    capsys):
    from tests.helpers.v092_harnesses import LoopbackMultiProviderServer
    from pedacito.llm import LLMClient
    with LoopbackMultiProviderServer(default_scenario={
            "provider": "openai", "text": "ok",
            "usage": {"prompt_tokens": 1000, "completion_tokens": 200,
                      "cached_tokens": 400, "reasoning_tokens": 80,
                      "total_tokens": 1200}}) as srv:
        root = tmp_path / "proj"
        root.mkdir()
        cfg = _cfg()
        cfg.base_url = srv.openai_base_url
        cfg._root = str(root)
        ledger = billing.create_task_ledger(
            "task_zero_infer", workspace_root=root, strict=False)
        session_ctx.bind_usage_ledger(
            cfg, ledger, root_task_id="task_zero_infer",
            session_id="ses_zero", campaign_id="", actor="ask",
            role="coordinator")
        with billing.use_ledger(ledger, cfg):
            client = LLMClient(cfg)
            assert client.chat([{"role": "user", "content": "hi"}], 200) == "ok"
        assert len(srv.requests) == 1
        rev = ledger.ledger_revision()
        for extra in (["--json"], ["--csv"], ["--refresh", "--breakdown", "all"]):
            code, out, err = _run(capsys, [
                "usage", "--root", str(root), "--tree", "task_zero_infer",
                *extra])
            assert code == 0, err
            assert out.strip()
            assert len(srv.requests) == 1
            assert ledger.ledger_revision() == rev
        assert srv.requests_for("openai") == srv.requests[:1]
