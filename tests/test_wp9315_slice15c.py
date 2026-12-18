"""WP-9315 P1 (Slice 15C): delegation vs baseline comparison & default policy.

Covered behaviours
------------------
* the frozen registry: tasks, seeds, budgets and expected results are stable,
  hashed and carried in every report (``registry_sha256``);
* identical tasks run through all four execution modes -- baseline (no
  delegation), sequential roles on one resident model, resident specialists
  and independent parallel devices -- with paired repeats per (task, repeat);
* the report carries sample sizes, dispersion (mean/std/p50/p95), corrections,
  latency and throughput per mode and per task;
* hardware this machine lacks (second GPU / LAN) is refused by the real
  capacity planner and explicitly marked ``not_tested`` / unavailable with the
  planner's reason -- never silently skipped;
* simulated execution is deterministic: identical seeds produce identical
  samples, and correction/verification outcomes are task-level (identical
  across modes for the same task+repeat) so ``corrections_delta`` measures
  what delegation adds;
* the Slice 15C default policy retains the safe baseline unless a *tested*
  configuration proves every criterion: live hardware evidence, repeatable
  throughput gain, no extra corrections, no lost work, no policy failures and
  acceptable foreground performance. Simulated evidence never flips the
  default on its own;
* the live backend drives the real ``SubagentScheduler`` against an
  OpenAI-compatible endpoint: marker verification, correction retries, frozen
  budget enforcement and explicit not_tested marking all behave.
"""
from __future__ import annotations

import json
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import delegation_plan as dp
from pedacito.local_server import LocalHTTPServer
from scripts.bench_delegation_vs_baseline import (
    BASELINE_MODE,
    EXECUTION_MODES,
    FROZEN_TASKS,
    FROZEN_TIMING,
    LiveChatClient,
    build_cfg,
    registry_sha256,
    run_benchmark,
)

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / \
    "bench_delegation_vs_baseline.py"


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #

def _status_by_mode(report) -> dict[str, str]:
    return {row["mode"]: row["status"] for row in report["hardware"]["modes"]}


def _executed(report, mode=None, task_id=None):
    out = []
    for s in report["samples"]:
        if s["status"] not in ("done", "failed"):
            continue
        if mode is not None and s["mode"] != mode:
            continue
        if task_id is not None and s["task_id"] != task_id:
            continue
        out.append(s)
    return out


def _live_report(comparison: dict | None = None, *, backend: str = "live",
                 tested_modes=("resident_pair",),
                 policy_failures_total: int = 0) -> dict:
    """Minimal synthetic report for policy-criterion unit tests."""
    base_entry = {
        "paired_n": 9,
        "throughput_gain_mean": 1.9,
        "throughput_gain_repeatable": True,
        "corrections_delta": 0,
        "lost_work": 0,
        "policy_failures": 0,
        "foreground_p95_ms": 40.0,
    }
    entry = dict(base_entry)
    if comparison:
        entry.update(comparison)
    modes = [{"mode": m, "status": "tested"} for m in tested_modes]
    modes.append({"mode": BASELINE_MODE, "status": "tested"})
    return {
        "backend": backend,
        "hardware": {"modes": modes},
        "summary": {
            "comparison": {"resident_pair": entry},
            "policy_failures_total": policy_failures_total,
        },
    }


def _failed_names(decision) -> set[str]:
    return {c.name for c in decision.failed_criteria()}


# --------------------------------------------------------------------------- #
# fake OpenAI-compatible server for live-backend tests
# --------------------------------------------------------------------------- #

class _FakeHandler(BaseHTTPRequestHandler):
    # class-level behaviour switches set per test
    omit_marker = False
    huge_usage = False

    def log_message(self, *a):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        req = json.loads(self.rfile.read(n) or b"{}")
        last = (req.get("messages") or [{}])[-1].get("content", "")
        if self.omit_marker:
            content = "working on it but forgot the marker"
        else:
            content = "done: TASK_T1_DONE TASK_T2_DONE TASK_T3_DONE"
        completion = 99999 if self.huge_usage else 40
        body = {
            "choices": [{"message": {"content": content},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 100, "completion_tokens": completion},
        }
        del last
        b = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)


@pytest.fixture(scope="module")
def fake_openai_server():
    srv = LocalHTTPServer(("127.0.0.1", 0), _FakeHandler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}/v1"
    srv.shutdown()
    srv.server_close()


# --------------------------------------------------------------------------- #
# 1. frozen registry
# --------------------------------------------------------------------------- #

def test_frozen_registry_is_stable_and_complete():
    h1 = registry_sha256()
    h2 = registry_sha256(FROZEN_TASKS)
    assert h1 == h2 and len(h1) == 64
    assert len(FROZEN_TASKS) >= 3
    ids = {t.task_id for t in FROZEN_TASKS}
    assert len(ids) == len(FROZEN_TASKS)
    for task in FROZEN_TASKS:
        assert task.seed > 0
        assert task.max_tokens > 0
        assert task.max_cost_usd >= 0.0
        assert task.deadline_s > 0.0
        # the expected result is frozen into the task prompt itself, so
        # simulated and live backends verify the identical frozen task
        assert task.expected_marker in task.prompt
    assert FROZEN_TIMING["stage_task_time_s"] < FROZEN_TIMING["task_time_s"]
    for key in ("task_time_s", "stage_task_time_s", "load_latency_s",
                "swap_latency_s", "queue_s"):
        assert key in FROZEN_TIMING


def test_frozen_registry_is_reported_in_every_report():
    report = run_benchmark(repeats=1, topology="single")
    frozen = report["frozen"]
    assert frozen["registry_sha256"] == registry_sha256()
    assert frozen["repeats"] == 1
    assert [t["task_id"] for t in frozen["tasks"]] == \
        [t.task_id for t in FROZEN_TASKS]
    assert frozen["timing_model"] == dict(FROZEN_TIMING)
    assert "max_tokens" in frozen["tasks"][0]
    assert "max_cost_usd" in frozen["tasks"][0]
    assert "expected_marker" in frozen["tasks"][0]
    assert "seed" in frozen["tasks"][0]


# --------------------------------------------------------------------------- #
# 2. paired comparison across the four modes + hardware marking
# --------------------------------------------------------------------------- #

def test_single_topology_marks_missing_parallel_hardware_untested():
    report = run_benchmark(repeats=2, topology="single")
    statuses = _status_by_mode(report)
    assert statuses[BASELINE_MODE] == "tested"
    assert statuses["sequential_reuse"] == "tested"
    # no second GPU and no LAN here -> the real planner refuses both
    assert statuses["resident_pair"] == "not_tested"
    assert statuses["parallel_independent"] == "not_tested"
    rows = {row["mode"]: row for row in report["hardware"]["modes"]}
    for mode in ("resident_pair", "parallel_independent"):
        row = rows[mode]
        assert row["reason"], "not_tested must carry the planner's reason"
        assert row["reason_code"] == "no_independent_capacity"
        assert "parallel" in row["reason"] or "GPU" in row["reason"]
        # explicitly marked in the samples too -- never silently skipped
        marked = [s for s in report["samples"]
                  if s["mode"] == mode and s["status"] == "not_tested"]
        assert len(marked) == 2 * len(FROZEN_TASKS)
        assert all(s["policy_failures"] == 0 for s in marked)
    # the report never claims results for untested hardware
    assert "resident_pair" not in report["summary"]["comparison"] or \
        report["summary"]["comparison"]["resident_pair"]["paired_n"] == 0
    assert report["policy"]["enabled"] is False
    assert report["policy"]["mode"] == BASELINE_MODE


def test_all_four_modes_run_when_hardware_exists_and_are_paired():
    report = run_benchmark(repeats=3, topology="dual_gpu")
    statuses = _status_by_mode(report)
    assert statuses[BASELINE_MODE] == "tested"
    for mode in ("sequential_reuse", "resident_pair", "parallel_independent"):
        assert statuses[mode] == "tested", mode
    # paired runs: every (task, repeat) has a sample in every mode
    per_key: dict[tuple[str, int], set[str]] = {}
    for s in report["samples"]:
        per_key.setdefault((s["task_id"], s["rep"]), set()).add(s["mode"])
    assert len(per_key) == len(FROZEN_TASKS) * 3
    for modes in per_key.values():
        assert modes == set(EXECUTION_MODES)
    # repeat-major pairing: rep 0 fully precedes rep 1 in the sample stream
    reps = [s["rep"] for s in report["samples"]]
    assert reps == sorted(reps)


def test_report_carries_sizes_dispersion_corrections_latency_throughput():
    report = run_benchmark(repeats=3, topology="dual_gpu")
    per_mode = report["summary"]["per_mode_task"]
    assert per_mode, "summary must exist"
    for key, stats in per_mode.items():
        mode, task_id = key.split("/", 1)
        assert stats["sample_size"] == 3
        assert stats["n"] == 3
        wall = stats["wall_s"]
        assert wall["count"] == 3
        for field in ("mean", "std", "min", "p50", "p95", "max"):
            assert field in wall
        assert wall["std"] >= 0.0
        assert wall["min"] <= wall["p50"] <= wall["max"]
        assert "corrections_total" in stats
        assert "throughput_tasks_per_hour" in stats
        assert stats["throughput_tasks_per_hour"] > 0.0
        assert stats["foreground_p95_ms"] is not None
        assert stats["foreground_p95_ms"] <= dp.DEFAULT_FOREGROUND_BUDGET_MS
    comparison = report["summary"]["comparison"]
    for mode in ("sequential_reuse", "resident_pair", "parallel_independent"):
        entry = comparison[mode]
        assert entry["paired_n"] == len(FROZEN_TASKS) * 3
        assert isinstance(entry["throughput_gain_repeatable"], bool)
        for field in ("throughput_gain_mean", "corrections_delta",
                      "lost_work", "policy_failures", "foreground_p95_ms",
                      "throughput_tasks_per_hour",
                      "baseline_throughput_tasks_per_hour"):
            assert field in entry


def test_simulated_backend_is_deterministic_and_task_level():
    r1 = run_benchmark(repeats=3, topology="dual_gpu")
    r2 = run_benchmark(repeats=3, topology="dual_gpu")
    s1 = [s for s in r1["samples"] if s["status"] in ("done", "failed")]
    s2 = [s for s in r2["samples"] if s["status"] in ("done", "failed")]
    assert json.dumps(s1, sort_keys=True) == json.dumps(s2, sort_keys=True)
    # correction/verification outcomes are task-level: identical across modes
    # for the same (task, repeat), so corrections_delta measures the mode
    by_key = {(s["task_id"], s["rep"], s["mode"]): s for s in s1}
    for task in FROZEN_TASKS:
        for rep in range(3):
            base = by_key[(task.task_id, rep, BASELINE_MODE)]
            for mode in ("sequential_reuse", "resident_pair",
                         "parallel_independent"):
                cand = by_key[(task.task_id, rep, mode)]
                assert cand["verified"] == base["verified"]
                assert cand["corrections"] == base["corrections"]
                assert cand["lost_work"] == base["lost_work"]


def test_benchmark_rejects_bad_inputs():
    with pytest.raises(ValueError):
        run_benchmark(backend="nope")
    with pytest.raises(ValueError):
        run_benchmark(repeats=0)
    with pytest.raises(ValueError):
        run_benchmark(tasks=[])
    with pytest.raises(ValueError):
        build_cfg("quantum")


# --------------------------------------------------------------------------- #
# 3. default policy gate
# --------------------------------------------------------------------------- #

def test_policy_retains_baseline_without_evidence():
    for report in (None, {}, {"backend": "live"}):
        decision = dp.default_delegation_policy(report)
        assert decision.enabled is False
        assert decision.mode == BASELINE_MODE
        assert decision.candidate == ""
        assert any("safe baseline" in r for r in decision.reasons)
    # evidence_path missing or corrupt never raises
    assert dp.default_delegation_policy(
        evidence_path="/nonexistent/report.json").mode == BASELINE_MODE


def test_policy_simulated_evidence_never_enables_by_default():
    # dual_gpu simulated run: resident_pair clears every outcome criterion
    # (gain ~1.9, zero corrections delta, no lost work, fg inside budget)...
    report = run_benchmark(repeats=3, topology="dual_gpu")
    entry = report["summary"]["comparison"]["resident_pair"]
    assert entry["throughput_gain_mean"] >= dp.DEFAULT_MIN_THROUGHPUT_GAIN
    assert entry["throughput_gain_repeatable"] is True
    assert entry["corrections_delta"] <= 0
    assert entry["lost_work"] == 0
    # ...but simulated evidence alone retains the safe baseline
    decision = dp.evaluate_delegation_default_policy(report)
    assert decision.enabled is False
    assert decision.mode == BASELINE_MODE
    assert decision.candidate == "resident_pair"
    assert "hardware_evidence" in _failed_names(decision)
    # an explicit override may evaluate simulated evidence anyway
    override = dp.evaluate_delegation_default_policy(
        report, allow_simulated_evidence=True)
    assert override.enabled is True
    assert override.mode == "resident_pair"


def test_policy_enables_only_when_every_criterion_passes():
    decision = dp.evaluate_delegation_default_policy(_live_report())
    assert decision.enabled is True
    assert decision.mode == "resident_pair"
    assert decision.candidate == "resident_pair"
    assert not decision.failed_criteria()
    assert {c.name for c in decision.criteria} == set(dp.POLICY_CRITERION_NAMES)

    failures = [
        ("throughput_repeatable_gain", {"throughput_gain_repeatable": False}),
        ("throughput_repeatable_gain", {"throughput_gain_mean": 1.05}),
        ("no_extra_corrections", {"corrections_delta": 1}),
        ("no_lost_work", {"lost_work": 1}),
        ("foreground_acceptable", {"foreground_p95_ms": 300.0}),
        ("foreground_acceptable", {"foreground_p95_ms": None}),
    ]
    for criterion, override in failures:
        decision = dp.evaluate_delegation_default_policy(
            _live_report(override))
        assert decision.enabled is False, override
        assert decision.mode == BASELINE_MODE
        assert criterion in _failed_names(decision)
        assert any("safe baseline" in r for r in decision.reasons)

    # report-level policy failures block even when the candidate is clean
    decision = dp.evaluate_delegation_default_policy(
        _live_report(policy_failures_total=2))
    assert decision.enabled is False
    assert "no_policy_failures" in _failed_names(decision)

    # no live backend -> no hardware evidence
    decision = dp.evaluate_delegation_default_policy(
        _live_report(backend="simulated"))
    assert decision.enabled is False
    assert "hardware_evidence" in _failed_names(decision)

    # hardware missing -> nothing tested -> nothing can be certified
    decision = dp.evaluate_delegation_default_policy(
        _live_report(tested_modes=()))
    assert decision.enabled is False
    assert decision.candidate == ""
    assert "mode_tested" in _failed_names(decision)
    for name in ("throughput_repeatable_gain", "no_extra_corrections",
                 "no_lost_work", "foreground_acceptable"):
        assert name in _failed_names(decision)


def test_policy_candidate_is_highest_gain_tested_mode():
    report = _live_report(tested_modes=())
    report["hardware"]["modes"] = [
        {"mode": BASELINE_MODE, "status": "tested"},
        {"mode": "sequential_reuse", "status": "not_tested",
         "reason": "single GPU"},
        {"mode": "resident_pair", "status": "tested"},
        {"mode": "parallel_independent", "status": "tested"},
    ]
    report["summary"]["comparison"] = {
        "sequential_reuse": {"paired_n": 9, "throughput_gain_mean": 9.0},
        "resident_pair": {"paired_n": 9, "throughput_gain_mean": 1.5},
        "parallel_independent": {"paired_n": 9, "throughput_gain_mean": 2.5},
    }
    decision = dp.evaluate_delegation_default_policy(report)
    # the untested mode's huge gain never wins; the best *tested* mode does
    assert decision.candidate == "parallel_independent"
    # a tested mode without paired samples is not a candidate either
    report["summary"]["comparison"]["parallel_independent"]["paired_n"] = 0
    decision = dp.evaluate_delegation_default_policy(report)
    assert decision.candidate == "resident_pair"


def test_default_policy_reads_evidence_path(tmp_path):
    # a synthetic LIVE report enables through the file
    live_path = tmp_path / "live_report.json"
    live_path.write_text(json.dumps(_live_report()), encoding="utf-8")
    decision = dp.default_delegation_policy(evidence_path=live_path)
    assert decision.enabled is True
    assert decision.mode == "resident_pair"

    # the harness's simulated report re-evaluates STRICTLY through the file:
    # the recorded decision in the report never downgrades the gate
    report = run_benchmark(repeats=2, topology="dual_gpu",
                           allow_simulated_evidence=True)
    assert report["policy"]["enabled"] is True
    path = tmp_path / "deleg_report.json"
    path.write_text(json.dumps(report), encoding="utf-8")
    strict = dp.default_delegation_policy(evidence_path=path)
    assert strict.enabled is False
    assert strict.mode == BASELINE_MODE
    override = dp.default_delegation_policy(evidence_path=path,
                                            allow_simulated_evidence=True)
    assert override.enabled is True
    assert override.mode == report["policy"]["mode"]
    # corrupt evidence -> baseline, never raises
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    assert dp.default_delegation_policy(evidence_path=bad).mode == \
        BASELINE_MODE


def test_policy_denial_counts_as_policy_failure_and_blocks_default():
    def _drop_specialist(cfg):
        cfg.profiles.pop("specialist_b", None)

    report = run_benchmark(repeats=2, topology="dual_gpu",
                           cfg_mutator=_drop_specialist)
    statuses = _status_by_mode(report)
    assert statuses["resident_pair"] == "policy_denied"
    assert statuses["parallel_independent"] == "policy_denied"
    assert statuses["sequential_reuse"] == "tested"
    denied = [s for s in report["samples"]
              if s["status"] == "policy_denied"]
    assert denied
    assert all(s["policy_failures"] == 1 for s in denied)
    assert report["summary"]["policy_failures_total"] > 0
    decision = dp.evaluate_delegation_default_policy(report)
    assert decision.enabled is False
    assert "no_policy_failures" in _failed_names(decision)


# --------------------------------------------------------------------------- #
# 4. live backend against a real (fake) endpoint
# --------------------------------------------------------------------------- #

def test_live_backend_verifies_and_marks_untested_modes(fake_openai_server):
    report = run_benchmark(backend="live", topology="single", repeats=1,
                           base_url=fake_openai_server, model="fake-model")
    assert report["backend"] == "live"
    statuses = _status_by_mode(report)
    assert statuses[BASELINE_MODE] == "tested"
    assert statuses["sequential_reuse"] == "tested"
    # single topology: second GPU / LAN missing -> explicitly not tested
    assert statuses["resident_pair"] == "not_tested"
    assert statuses["parallel_independent"] == "not_tested"
    base = _executed(report, mode=BASELINE_MODE)
    seq = _executed(report, mode="sequential_reuse")
    assert len(base) == len(FROZEN_TASKS)
    assert len(seq) == len(FROZEN_TASKS)
    assert all(s["status"] == "done" and s["verified"] for s in base + seq)
    assert all(s["wall_s"] > 0.0 for s in base + seq)
    assert all(s["corrections"] == 0 for s in base + seq)
    # live evidence, but sequential delegation shows no repeatable throughput
    # gain against the parent -> the safe baseline is retained
    decision = dp.evaluate_delegation_default_policy(report)
    assert decision.enabled is False
    assert decision.mode == BASELINE_MODE
    assert decision.candidate == "sequential_reuse"


def test_live_backend_counts_marker_corrections(fake_openai_server):
    _FakeHandler.omit_marker = True
    try:
        report = run_benchmark(backend="live", topology="single", repeats=1,
                               base_url=fake_openai_server, model="fake-model")
    finally:
        _FakeHandler.omit_marker = False
    executed = _executed(report)
    assert executed
    # every run retried once for the missing marker, then failed verification
    assert all(s["corrections"] >= 1 for s in executed)
    assert all(not s["verified"] and s["lost_work"] for s in executed)
    decision = dp.evaluate_delegation_default_policy(report)
    assert decision.enabled is False
    assert "no_lost_work" in _failed_names(decision) or \
        "throughput_repeatable_gain" in _failed_names(decision)


def test_live_backend_enforces_frozen_token_budget(fake_openai_server):
    _FakeHandler.huge_usage = True
    try:
        report = run_benchmark(backend="live", topology="single", repeats=1,
                               tasks=[FROZEN_TASKS[0]],
                               base_url=fake_openai_server, model="fake-model")
    finally:
        _FakeHandler.huge_usage = False
    executed = _executed(report)
    assert executed
    assert all(s["tokens_out"] > FROZEN_TASKS[0].max_tokens
               for s in executed)
    assert all(s["status"] == "failed" and s["lost_work"] for s in executed)


def test_live_chat_client_parses_openai_payload(fake_openai_server):
    client = LiveChatClient(fake_openai_server, "fake-model", timeout_s=10.0)
    res = client.chat([{"role": "user", "content": "hello"}], max_tokens=64)
    assert "TASK_T1_DONE" in res["content"]
    assert res["tokens_in"] == 100
    assert res["tokens_out"] == 40
    assert res["latency_s"] >= 0.0
    assert client.cfg.base_url == fake_openai_server
    assert client.cfg.model == "fake-model"


# --------------------------------------------------------------------------- #
# 5. CLI end to end
# --------------------------------------------------------------------------- #

def test_cli_prints_json_report_and_keeps_safe_baseline(tmp_path):
    out = tmp_path / "report.json"
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--repeats", "2", "--topology",
         "single", "--json", "--out", str(out)],
        capture_output=True, text=True, timeout=180,
        encoding="utf-8", cwd=str(SCRIPT.parents[1]))
    assert proc.returncode == 0, proc.stderr
    report = json.loads(proc.stdout)
    assert report["work_package"] == "WP-9315"
    assert report["slice"] == "15C"
    assert report["backend"] == "simulated"
    assert report["policy"]["enabled"] is False
    assert report["policy"]["mode"] == BASELINE_MODE
    assert _status_by_mode(report)["resident_pair"] == "not_tested"
    assert out.exists()
    written = json.loads(out.read_text(encoding="utf-8"))
    assert written["frozen"]["registry_sha256"] == registry_sha256()