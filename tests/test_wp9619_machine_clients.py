"""WP-9619 P0 machine clients: RPC/daemon usage and Python/JS SDK wiring."""
from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import billing, daemon, rpc, session_ctx  # noqa: E402
from pedacito import usage_reporting as ur  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.sdk import (AsyncPedacitoClient, PedacitoClient)  # noqa: E402
from pedacito.sdk import conformance  # noqa: E402
from pedacito.sdk.types import UsageReport  # noqa: E402


def _cfg() -> Config:
    cfg = Config()
    cfg.base_url = "http://127.0.0.1:9999/v1"
    cfg.provider = "openai"
    cfg.model = "gpt-mock"
    cfg.tier = "hosted"
    cfg.active_tier = "hosted"
    cfg.active_profile = "mock"
    cfg.api_key = "sk-mock-wp9619-mc-000000000000"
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


def _make_ledger(root: Path, *, session_id="ses_rpc_1"):
    cfg = _cfg()
    ledger = billing.create_task_ledger(
        "task_rpc_usage", workspace_root=root, strict=False)
    session_ctx.bind_usage_ledger(
        cfg, ledger, root_task_id="task_rpc_usage",
        session_id=session_id, campaign_id="camp_rpc_1",
        actor="rpc-test", role="worker")
    q = billing.quote_attempt(
        cfg, payload={"model": cfg.model,
                      "messages": [{"role": "user", "content": "hi"}]},
        max_tokens=200, wire_model=cfg.model,
        root_task_id="task_rpc_usage")
    rid = ledger.reserve(q)
    ledger.mark_dispatched(rid)
    cost = billing.compute_actual_cost(q, {
        "prompt_tokens": 1000, "completion_tokens": 200,
        "cached_tokens": 400, "reasoning_tokens": 80,
        "total_tokens": 1200})
    ledger.settle(rid, cost, seconds=0.1)
    return cfg, ledger


def _server():
    return rpc.RpcServer(
        run=lambda *a, **k: None, explain=lambda q: q,
        status=lambda: {"profile": "mock"}, switch=lambda ref, kind: ref)


def test_rpc_usage_returns_versioned_report_read_only(tmp_path):
    cfg, ledger = _make_ledger(tmp_path)
    token = rpc.bind_run_context(cfg=cfg, root=tmp_path,
                                 args=SimpleNamespace(cmd="rpc"))
    try:
        srv = _server()
        rev = ledger.ledger_revision()
        frame = srv.dispatch({"id": 1, "method": "usage",
                              "params": {"scope": "session",
                                         "timezone": "UTC",
                                         "breakdowns": ["provider"]}})
        assert frame["ok"] is True, frame
        result = frame["result"]
        assert result["contract"] == ur.CONTRACT
        assert result["schema_version"] == 1
        assert result["summary"]["known_cost"]["amount_micro_usd"] == 3000
        assert len(result["detail"]["attempts"]) == 1
        assert result["detail"]["attempts"][0]["session_id"] == "ses_rpc_1"
        assert ledger.ledger_revision() == rev
        assert "usage" in rpc.describe()["methods"]
        # Arbitrary paths are refused; sibling sessions rejected when bound.
        cfg._session_id = "ses_rpc_1"
        bad = srv.dispatch({"id": 2, "method": "usage",
                            "params": {"ledger_path": "/etc/passwd"}})
        assert bad["ok"] is False and "not authorized" in bad["error"]
        sibling = srv.dispatch({"id": 3, "method": "usage",
                                "params": {"session_id": "ses_sibling"}})
        assert sibling["ok"] is False and "not authorized" in sibling["error"]
        bad_tz = srv.dispatch({"id": 4, "method": "usage",
                               "params": {"timezone": "Bad/Zone"}})
        assert bad_tz["ok"] is False
    finally:
        rpc.reset_run_context(token)


def test_daemon_session_usage_authorized_and_private(tmp_path):
    cfg, ledger = _make_ledger(tmp_path, session_id="ses_daemon_1")
    ctx = session_ctx.SessionContext(
        session_id="ses_daemon_1", root=tmp_path, cfg=cfg, mode="daemon")
    ws = daemon.WorkspaceSession(ctx=ctx, project_root=tmp_path,
                                 usage_ledger_path=str(ledger.ledger_path),
                                 usage_root_task_id="task_rpc_usage")
    server = object.__new__(daemon.DaemonServer)
    status, payload = server._session_usage(ws)
    assert status == 200 and payload["ok"] is True
    assert payload["contract"] == ur.CONTRACT
    assert payload["summary"]["known_cost"]["amount_micro_usd"] == 3000
    assert payload["detail"]["attempts"][0]["session_id"] == "ses_daemon_1"
    status, payload = server._session_usage(
        ws, body={"session_id": "ses_sibling"})
    assert status == 403 and "authorized" in payload["error"]
    status, payload = server._session_usage(
        ws, body={"ledger_path": "/etc/passwd"})
    assert status == 403 and "not authorized" in payload["error"]
    status, payload = server._session_usage(ws, query={"scope": ["bad"]})
    assert status == 400


def _fake(tmp_path):
    script = conformance.write_fake_server(tmp_path / "fake_rpc_machine.py")
    return conformance.fake_server_argv(script)


def test_python_sdk_sync_and_async_usage(tmp_path):
    argv = _fake(tmp_path)
    with PedacitoClient(tmp_path, argv=argv, timeout_s=15.0) as client:
        report = client.usage(scope="session", timezone="UTC")
        assert isinstance(report, UsageReport)
        assert report.contract == ur.CONTRACT
        assert report["schema_version"] == 1
        assert report.coverage["dispatched_attempts"] == 0
        assert report.identity["timezone_reporting"] == "UTC"

    async def _run():
        async with AsyncPedacitoClient(tmp_path, argv=argv,
                                       timeout_s=15.0) as client:
            report = await client.usage(scope="day", timezone="UTC",
                                        breakdowns=["provider"])
            assert isinstance(report, UsageReport)
            assert report.contract == ur.CONTRACT
            assert report["detail"]["attempts"] == []
    asyncio.run(_run())


def test_js_sdk_usage_against_fake_server(tmp_path):
    fake = tmp_path / "fake_rpc_js.py"
    conformance.write_fake_server(fake)
    module = (Path(__file__).resolve().parents[1]
              / "sdks" / "js" / "src" / "index.mjs").as_uri()
    script = f"""
import {{ PedacitoClient }} from {json.dumps(module)};
const client = new PedacitoClient(".", {{
  argv: [{json.dumps(sys.executable)}, {json.dumps(str(fake))}],
  timeoutMs: 15000,
}});
try {{
  await client.start();
  const report = await client.usage({{ scope: "session", timezone: "UTC",
                                     breakdowns: "provider" }});
  console.log(JSON.stringify({{ contract: report.contract,
                               schema: report.schema_version,
                               timezone: report.identity.timezone_reporting }}));
}} finally {{
  await client.close();
}}
"""
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout.strip().splitlines()[-1])
    assert data == {"contract": ur.CONTRACT, "schema": 1, "timezone": "UTC"}
