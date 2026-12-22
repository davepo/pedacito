"""ACC-2: concurrent last-cent strict reservations serialize once."""
from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pedacito import billing  # noqa: E402
from tests._v096_r07_helpers import WORKER_SRC, _spawn_worker  # noqa: E402
from tests.helpers.v092_harnesses import LoopbackMultiProviderServer  # noqa: E402


def test_acc2_last_cent_two_processes_reserve_once(tmp_path):
    usage = {"prompt_tokens": 3000, "completion_tokens": 500,
             "cached_tokens": 0, "reasoning_tokens": 0}
    held = {"provider": "openai", "model": "gpt-mock",
            "text": "LASTCENT-OK", "usage": usage, "delay": 0.5}
    good = {"provider": "openai", "model": "gpt-mock",
            "text": "LASTCENT-OK", "usage": usage}
    worker = tmp_path / "worker.py"
    worker.write_text(WORKER_SRC, encoding="utf-8")
    ledger_path = tmp_path / "shared" / "ledger.json"
    ledger_path.parent.mkdir(parents=True)
    go = tmp_path / "go"
    with LoopbackMultiProviderServer(
            scenarios=[held], default_scenario=good) as srv:
        procs = []
        for name in ("a", "b"):
            root = tmp_path / name
            root.mkdir()
            args = {
                "root": str(root), "base_url": srv.openai_base_url,
                "ledger": str(ledger_path), "job": "job-" + name,
                "cap": 0.01, "ready": str(tmp_path / f"ready-{name}"),
                "go": str(go), "done": str(tmp_path / f"done-{name}"),
                "prompt": "quote", "max_tokens": 500,
            }
            procs.append(_spawn_worker(worker, args))
        try:
            for name in ("a", "b"):
                deadline = time.monotonic() + 15
                while not (tmp_path / f"ready-{name}").exists() \
                        and time.monotonic() < deadline:
                    time.sleep(0.02)
            go.write_text("go", encoding="utf-8")
            for name in ("a", "b"):
                deadline = time.monotonic() + 20
                while not (tmp_path / f"done-{name}").exists() \
                        and time.monotonic() < deadline:
                    time.sleep(0.05)
        finally:
            for proc in procs:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=5)
        posts = srv.requests_for("openai")
    assert len(posts) == 1
    results = [json.loads((tmp_path / f"done-{n}").read_text(encoding="utf-8"))
               for n in ("a", "b")]
    winners = [r for r in results if r.get("output") == "LASTCENT-OK"]
    losers = [r for r in results if r.get("error")]
    assert len(winners) == 1 and len(losers) == 1
    assert "Budget" in losers[0]["error"] or "cap" in losers[0]["error"].lower()
    ledger = billing.BillingLedger(
        ledger_path, root_task_id="inspect", max_cost_usd=0.01, strict=True)
    receipt = ledger.export_receipt()
    totals = receipt["totals"]
    assert totals["settled_attempts"] == 1
    assert totals["refused_attempts"] == 1
    assert totals["metered_api_usd"] == pytest.approx(0.01, abs=1e-9)
    assert totals["outstanding_usd"] == 0.0


