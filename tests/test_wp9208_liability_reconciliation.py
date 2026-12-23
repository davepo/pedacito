"""WP-12 (R13-F4/R14-F4): explicit $2 liability diagnostic + stale retry spend sync.

Focused regression:
* the hard $2.00 per-call liability ceiling is surfaced explicitly (not silent)
  and --max-cost cannot raise it; effective limits/scope are exposed;
* a two-client stale-state retry on the same daemon session reuses the
  authoritative task ledger, refreshes actual spend, and refuses before any
  new dispatch instead of granting a fresh per-task budget.
"""
from __future__ import annotations

import dataclasses
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import billing, daemon, index as index_mod  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.llm import BudgetExceeded  # noqa: E402


def _quote(cfg: Config, bound: float, tag: str):
    q = billing.quote_attempt(
        cfg,
        payload={
            "model": cfg.model,
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 128,
        },
        max_tokens=128,
    )
    return dataclasses.replace(
        q,
        quote_id=f"qt_{tag}",
        attempt_id=f"att_{tag}",
        request_id=f"req_{tag}",
        upper_bound_usd=bound,
        defensible_upper_bound_usd=bound,
        upper_bound_proven=True,
        count_confidence=billing.COUNT_DEFENSIBLE_UPPER_BOUND,
        unknown_components=(),
    )


def test_daemon_reports_reservation_ceiling_without_receipt_message(monkeypatch):
    from types import SimpleNamespace

    scope = daemon._DaemonBudgetScope(None, SimpleNamespace(cfg=Config(), root=None))
    scope.billing = billing
    monkeypatch.setattr(scope, "_receipt", lambda: {"entries": [
        {"status": "refused", "reason": "max_reservation_exceeded"},
    ]})
    assert f"${billing.MAX_LIABILITY_RESERVATION_USD:.4f}" in scope.refusal_detail()


def _daemon_cfg(root: Path) -> Config:
    cfg = Config()
    cfg.base_url = "http://127.0.0.1:9/v1"  # never contacted: runner is deterministic
    cfg.model = "gpt-mock"
    cfg.provider = "openai"
    cfg.tier = "hosted"
    cfg.active_tier = "hosted"
    cfg.active_profile = "mock"
    cfg.api_key = "sk-mock-wp12-000000000000"
    cfg.log_sessions = False
    cfg.log_events = False
    cfg.circuit_breaker = False
    cfg.use_memory = False
    cfg.use_skills = False
    cfg.allow_mcp = False
    cfg.git_context = False
    cfg.auto_fit = False
    cfg.context_tokens = 8192
    cfg.reserve_tokens = 2048
    cfg.max_tokens_answer = 128
    cfg.max_tokens_step = 256
    cfg.max_tokens_build = 256
    cfg.strict_cost_budget = True
    cfg.max_cost = 0.03
    cfg._root = str(root)
    cfg.price_input_per_mtok = 10.0
    cfg.price_output_per_mtok = 30.0
    cfg.sources["price_input_per_mtok"] = "profile 'mock' (explicit)"
    cfg.sources["price_output_per_mtok"] = "profile 'mock' (explicit)"
    return cfg


def test_strict_liability_diagnostic_and_stale_retry_authoritative_spend(tmp_path):
    # --- R13-F4: hard $2 per-call bound is explicit, not silent -------------
    cfg = _daemon_cfg(tmp_path / "liability")
    ledger = billing.create_task_ledger(
        "liability-task",
        max_cost_usd=5.0,
        strict=True,
        ledger_path=tmp_path / "liability.json",
    )
    with pytest.raises(billing.StrictBudgetRefusal) as exc:
        ledger.reserve(_quote(cfg, 2.5, "over-two"))
    assert exc.value.reason_code == "max_reservation_exceeded"
    message = str(exc.value)
    assert "$2.0000" in message
    assert "hard per-call safety ceiling" in message
    assert "--max-cost does not raise it" in message
    snap = ledger.snapshot()
    assert snap["budget_scope"] == "task"
    assert snap["effective_limits"]["scope"] == "task"
    assert snap["effective_limits"]["max_cost_usd"] == 5.0
    assert snap["effective_limits"]["per_call_liability_bound_usd"] == 2.0
    assert snap["effective_limits"]["hard_liability_ceiling_usd"] == 2.0
    assert snap["effective_limits"]["max_cost_raises_per_call_bound"] is False
    receipt = ledger.export_receipt()
    assert receipt["effective_limits"] == snap["effective_limits"]

    # --- R14-F4: two-client stale retry reflects authoritative spend --------
    root = tmp_path / "repo"
    root.mkdir()
    (root / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    dcfg = _daemon_cfg(root)
    index_mod.build(
        [str(root)], dcfg, client=None, summarise=False, root=root, verbose=False
    )
    dispatches: list[int] = []
    bound = 0.01966

    def runner(ctx, task, apply_=False, pinned=None, review=False):
        led = billing.current_ledger(ctx.cfg)
        assert led is not None
        q = _quote(ctx.cfg, bound, str(len(dispatches)))
        for _ in range(20):
            try:
                rid = led.reserve(q)
            except billing.StrictBudgetRefusal as e:
                raise BudgetExceeded(str(e)) from e
            led.mark_dispatched(rid)
            led.record_wire_post(rid)
            cost = billing.compute_actual_cost(
                q, {"prompt_tokens": 100, "completion_tokens": 100}
            )
            led.settle(rid, cost)
            dispatches.append(1)
        return {
            "reply": "ok",
            "changed_files": [],
            "tokens": {"prompt": 0, "completion": 0, "total": 0},
            "cost_usd": 0.0,
        }

    srv = daemon.DaemonServer(
        state_dir=tmp_path / "state", cfg=dcfg, runner=runner
    )
    info = srv.start()

    def http(method: str, path: str, body=None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            str(info["url"]).rstrip("/") + path,
            data=data,
            headers={
                "Authorization": f"Bearer {info['token']}",
                "Content-Type": "application/json",
            },
            method=method,
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8") or "{}")
        except urllib.error.HTTPError as err:
            try:
                return err.code, json.loads(err.read().decode("utf-8") or "{}")
            except Exception:
                return err.code, {"error": str(err)}

    def wait_idle(ws) -> None:
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if not ws.workers and ws.state not in ("running", "waiting_permission"):
                return
            time.sleep(0.02)
        raise AssertionError("daemon session did not settle")

    try:
        code, created = http("POST", "/v1/sessions", {"root": str(root)})
        assert code == 201, created
        sid = created["session_id"]

        # Client A spends to the strict boundary (3 settled calls = $0.012).
        code, body = http(
            "POST",
            f"/v1/sessions/{sid}/prompt",
            {"task": "go", "apply": False, "client_id": "client-A"},
        )
        assert code == 202, body
        ws = srv.get_session(sid)
        wait_idle(ws)
        assert len(dispatches) == 3
        _, meta1 = http("GET", f"/v1/sessions/{sid}")
        ledger1 = meta1["usage_ledger_path"]
        assert meta1["budget_scope"] == "task"
        assert meta1["effective_limits"]["scope"] == "task"
        assert meta1["per_call_liability_bound_usd"] == 2.0
        assert meta1["hard_liability_ceiling_usd"] == 2.0
        assert meta1["authoritative_spent_usd"] == pytest.approx(0.012)
        assert "$0.0120 already spent" in str(meta1["error"])
        receipt1 = json.loads(Path(meta1["receipt_path"]).read_text(encoding="utf-8"))
        assert sum(
            1 for e in receipt1["entries"] if e.get("status") == "settled"
        ) == 3

        # Client B (stale state) retries the same session: no fresh budget and
        # no new dispatch; the authoritative ledger/error report $0.0120.
        code, body = http(
            "POST",
            f"/v1/sessions/{sid}/prompt",
            {"task": "retry: go", "apply": False, "client_id": "client-B"},
        )
        assert code == 202, body
        wait_idle(ws)
        assert len(dispatches) == 3, "stale retry must not get a fresh budget"
        _, meta2 = http("GET", f"/v1/sessions/{sid}")
        assert meta2["usage_ledger_path"] == ledger1
        assert meta2["budget_root_task_id"] == meta1["budget_root_task_id"] == sid
        assert meta2["authoritative_spent_usd"] == pytest.approx(0.012)
        assert "$0.0120 already spent" in str(meta2["error"])
        assert "$0.0300 cap" in str(meta2["error"])
        receipt2 = json.loads(Path(meta2["receipt_path"]).read_text(encoding="utf-8"))
        assert sum(
            1 for e in receipt2["entries"] if e.get("status") == "settled"
        ) == 3
    finally:
        srv.stop()
