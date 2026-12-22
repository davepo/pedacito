"""ACC-4: crash/disconnect retains liability with no duplicate POST/free release."""
from __future__ import annotations

import json
import signal
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pedacito import billing  # noqa: E402
from tests._v096_r07_helpers import WORKER_SRC, _spawn_worker  # noqa: E402
from tests.helpers.v092_harnesses import LoopbackMultiProviderServer  # noqa: E402


def test_acc4_crash_and_post_accept_disconnect_no_duplicate_or_free_release(
        tmp_path):
    usage = {"prompt_tokens": 3000, "completion_tokens": 500,
             "cached_tokens": 0, "reasoning_tokens": 0}
    prompt = "lorem ipsum dolor sit amet " * 75
    worker = tmp_path / "worker.py"
    worker.write_text(WORKER_SRC, encoding="utf-8")

    # Case 1: SIGKILL after durable reservation + accepted POST.
    root1 = tmp_path / "sigkill"
    root1.mkdir()
    ledger1 = root1 / "shared" / "ledger.json"
    ledger1.parent.mkdir(parents=True)
    hold = {"provider": "openai", "model": "gpt-mock", "text": "CRASH-OK",
            "usage": usage, "delay": 6.0}
    with LoopbackMultiProviderServer(default_scenario=hold) as srv:
        go = root1 / "go"
        args = {
            "root": str(root1 / "w"), "base_url": srv.openai_base_url,
            "ledger": str(ledger1), "job": "crash-a", "cap": 0.01,
            "ready": str(root1 / "ready"), "go": str(go),
            "done": str(root1 / "done"), "prompt": prompt,
            "max_tokens": 500,
        }
        proc = _spawn_worker(worker, args)
        deadline = time.monotonic() + 15
        while not (root1 / "ready").exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        go.write_text("go", encoding="utf-8")
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if srv.requests_for("openai"):
                break
            time.sleep(0.02)
        proc.send_signal(signal.SIGKILL)
        proc.wait(timeout=10)
        assert len(srv.requests_for("openai")) == 1
        resume_args = dict(args, root=str(root1 / "resume"),
                           job="crash-a-resume",
                           done=str(root1 / "resume-done.json"))
        resume_args.pop("ready")
        resume_args.pop("go")
        resume = _spawn_worker(worker, resume_args)
        out, err = resume.communicate(timeout=20)
        assert resume.returncode == 0, err
        resume_res = json.loads((root1 / "resume-done.json").read_text(encoding="utf-8"))
        assert resume_res["output"] is None
        assert "Budget" in (resume_res["error"] or "")
        assert len(srv.requests_for("openai")) == 1
    ledger = billing.BillingLedger(
        ledger1, root_task_id="inspect", max_cost_usd=0.01, strict=True)
    receipt = ledger.export_receipt()
    totals = receipt["totals"]
    assert totals["settled_attempts"] == 0
    assert totals["settled_usd"] == 0.0
    assert (totals["outstanding_usd"] + totals["ambiguous_liability_usd"]
            + totals["unknown_usd"]) > 0.0
    assert totals["refused_attempts"] >= 1

    # Case 2: post-accept disconnect (process alive), then restart.
    root2 = tmp_path / "disconnect"
    root2.mkdir()
    ledger2 = root2 / "shared" / "ledger.json"
    ledger2.parent.mkdir(parents=True)
    drop = {"provider": "openai", "model": "gpt-mock", "text": "CRASH-OK",
            "usage": usage, "delay": 0.2, "tcp_drop": True}
    with LoopbackMultiProviderServer(default_scenario=drop) as srv2:
        go2 = root2 / "go"
        args2 = {
            "root": str(root2 / "w"), "base_url": srv2.openai_base_url,
            "ledger": str(ledger2), "job": "crash-b", "cap": 0.01,
            "ready": str(root2 / "ready"), "go": str(go2),
            "done": str(root2 / "done"), "prompt": prompt,
            "max_tokens": 500,
        }
        proc2 = _spawn_worker(worker, args2)
        deadline = time.monotonic() + 15
        while not (root2 / "ready").exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        go2.write_text("go", encoding="utf-8")
        deadline = time.monotonic() + 20
        while not (root2 / "done").exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        proc2.wait(timeout=10)
        first = json.loads((root2 / "done").read_text(encoding="utf-8"))
        assert first["output"] is None and first["error"]
        assert len(srv2.requests_for("openai")) == 1
        resume_args2 = dict(args2, root=str(root2 / "resume"),
                            job="crash-b-resume",
                            done=str(root2 / "resume-done.json"))
        resume_args2.pop("ready")
        resume_args2.pop("go")
        resume2 = _spawn_worker(worker, resume_args2)
        out2, err2 = resume2.communicate(timeout=20)
        assert resume2.returncode == 0, err2
        res2 = json.loads((root2 / "resume-done.json").read_text(encoding="utf-8"))
        assert res2["output"] is None
        assert "Budget" in (res2["error"] or "")
        assert len(srv2.requests_for("openai")) == 1
    ledger_b = billing.BillingLedger(
        ledger2, root_task_id="inspect", max_cost_usd=0.01, strict=True)
    receipt_b = ledger_b.export_receipt()
    totals_b = receipt_b["totals"]
    assert totals_b["settled_attempts"] == 0
    assert totals_b["settled_usd"] == 0.0
    assert (totals_b["ambiguous_liability_usd"]
            + totals_b["unknown_usd"]) > 0.0


