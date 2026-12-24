"""ACC-5: strict CLI gate refusal visibility, recording, and missing-usage poison."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pedacito import billing, index as index_mod  # noqa: E402
from pedacito.config import load  # noqa: E402
from pedacito.llm import BudgetExceeded, LLMClient  # noqa: E402
from tests._v096_r07_helpers import (  # noqa: E402
    _hosted_cfg,
    _make_project,
    _run_cli,
    _write_cli_config,
)
from tests.helpers.v092_harnesses import LoopbackMultiProviderServer  # noqa: E402


def test_acc5_strict_gate_refusal_visible_recorded_and_missing_usage_poison(
        tmp_path):
    # A. CLI ask over cap: refusal visible, recorded, zero wire.
    root = tmp_path / "strict-ask"
    _make_project(root / "proj")
    with LoopbackMultiProviderServer(default_scenario={
        "provider": "openai", "text": "should not dispatch",
        "usage": {"prompt_tokens": 1000, "completion_tokens": 200},
    }) as srv:
        cfg_path = _write_cli_config(root / "config.toml",
                                      srv.openai_base_url)
        proc, out = _run_cli(root, [
            "ask", str(root / "proj"), "--profile", "mock", "--json",
            "--config", str(cfg_path), "--strict-cost",
            "--max-cost", "0.000001",
            "-t", "Report the current value of LIMIT in app.py.",
        ])
        assert proc.returncode != 0
        assert [r for r in srv.requests if r.get("method") == "POST"] == []
    low = out.lower()
    assert "strict" in low and "refus" in low or "cap" in low
    receipts = sorted((root / ".pedacito" / "receipts").glob("*.json"))
    assert receipts
    receipt = json.loads(receipts[-1].read_text(encoding="utf-8"))
    assert receipt["totals"]["refused_attempts"] >= 1
    assert receipt["totals"]["settled_attempts"] == 0

    # B. CLI auto over cap: refusal visible, plan task never ticked, no wire.
    root2 = tmp_path / "strict-auto"
    _make_project(root2 / "proj")
    plan = root2 / "proj" / "PLAN.md"
    plan.write_text("# Plan\n\n- [ ] Fix app.py\n", encoding="utf-8")
    with LoopbackMultiProviderServer(default_scenario={
        "provider": "openai", "text": "should not dispatch",
        "usage": {"prompt_tokens": 1000, "completion_tokens": 200},
    }) as srv:
        cfg_path = _write_cli_config(root2 / "config.toml",
                                      srv.openai_base_url)
        cfg = load(root=str(root2 / "proj"), explicit=cfg_path,
                   profile="mock")
        index_mod.build([str(root2 / "proj")], cfg, client=None,
                        summarise=False, root=root2 / "proj", verbose=False)
        proc2, out2 = _run_cli(root2, [
            "auto", str(root2 / "proj"), "--plan", "PLAN.md", "--apply",
            "--profile", "mock", "--config", str(cfg_path),
            "--strict-cost", "--max-cost", "0.000001", "--max-tasks", "1",
            "-y",
        ])
        assert proc2.returncode != 0
        assert [r for r in srv.requests if r.get("method") == "POST"] == []
    low2 = out2.lower()
    assert "strict" in low2 or "cap" in low2 or "budget" in low2 or "error" in low2
    assert "- [x]" not in plan.read_text(encoding="utf-8")
    assert "- [ ] Fix app.py" in plan.read_text(encoding="utf-8")

    # C. Missing-usage strict call: one POST only, refuse/poison, no free
    # settlement; follow-up refused before wire and recorded as refused.
    with LoopbackMultiProviderServer(default_scenario={
        "provider": "openai", "model": "gpt-mock",
        "missing_usage": True, "text": "POISON-CASE",
    }) as srv:
        cfg = _hosted_cfg(srv.openai_base_url, tmp_path=tmp_path)
        ledger_path = tmp_path / "poison" / "ledger.json"
        ledger = billing.BillingLedger(
            ledger_path, root_task_id="poison", max_cost_usd=1.0,
            strict=True)
        with billing.use_ledger(ledger, cfg):
            client = LLMClient(cfg)
            client.echo_stream = False
            with pytest.raises(BudgetExceeded):
                client.chat([{"role": "user", "content": "marker"}],
                            100, stream=False)
        assert len(srv.requests_for("openai")) == 1
        receipt = ledger.export_receipt()
        assert receipt["poisoned"] is True
        assert receipt["totals"]["settled_usd"] == 0.0
        amb = [e for e in receipt["entries"]
               if e["status"] == "ambiguous_retained"]
        assert len(amb) == 1
        assert amb[0]["actual_usd"] is None
        assert amb[0]["retained_liability_usd"] > 0.0
        with billing.use_ledger(ledger, cfg):
            client2 = LLMClient(cfg)
            client2.echo_stream = False
            with pytest.raises(BudgetExceeded):
                client2.chat([{"role": "user", "content": "marker"}],
                             100, stream=False)
        assert len(srv.requests_for("openai")) == 1
        receipt2 = ledger.export_receipt()
        assert receipt2["totals"]["refused_attempts"] >= 1
        assert receipt2["totals"]["settled_attempts"] == 0
