#!/usr/bin/env python3
"""WP-9315 P1 (Slice 15C): delegation vs baseline comparison & default policy.

Compares identical frozen tasks across four execution modes:

  (a) ``baseline``             -- no delegation; the parent model does the task
  (b) ``sequential_reuse``     -- two role stages run sequentially on ONE
                                  resident model (0-swap reuse)
  (c) ``resident_pair``        -- two already-resident specialist models run
                                  concurrently on parallel lanes
  (d) ``parallel_independent`` -- workers spread across independent GPU/LAN
                                  devices (cold loads priced in)

Tasks, seeds, budgets, expected results and the timing/outcome model are
frozen in this registry. Runs are paired per ``(task, repeat)`` -- every
repeat interleaves baseline and each testable delegation mode on the same
task -- and the report carries sample sizes, dispersion (mean/std/p50/p95),
corrections, latency and throughput per mode.

Execution backends
------------------
``simulated`` (default)
    Deterministic, seeded, pricing-driven model of each mode. It consumes the
    REAL planner: ``delegation_plan.build_delegation_plan`` validates every
    plan and ``plan_hardware_schedule`` / ``detect_hardware_capacity`` gate
    and price every mode. Always runnable with no hardware; the report is
    labelled ``backend: "simulated"`` and simulated evidence never flips the
    default policy on its own.
``live``
    Real OpenAI-compatible endpoint (``--base-url``). Delegation modes run
    through the real ``SubagentScheduler`` (leases, lanes, patch-back-free
    read-only roles, telemetry) with a live chat runner; baseline is a single
    real call on the parent model. Only ``live`` evidence can enable
    delegation by default (Slice 15C default policy).

Modes that need hardware this machine lacks (a second GPU / LAN endpoints)
are refused by the real capacity planner and reported as ``not_tested`` /
unavailable with the planner's reason -- never silently skipped.

The final report embeds the Slice 15C default-policy decision from
``pedacito.delegation_plan.evaluate_delegation_default_policy``: delegation
becomes the default only for a tested configuration with repeatable
throughput gains, no extra corrections, no lost work, no policy failures and
acceptable foreground performance; otherwise the safe baseline is retained.

Usage:
    python scripts/bench_delegation_vs_baseline.py --json
    python scripts/bench_delegation_vs_baseline.py \
        --topology dual_gpu --repeats 5 --out /tmp/opencode/deleg_report.json
    python scripts/bench_delegation_vs_baseline.py \
        --backend live --base-url http://127.0.0.1:8931/v1 --model fake-model
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import shutil
import statistics
import sys
import tempfile
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from pedacito import delegation_plan as dp  # noqa: E402

SCHEMA_VERSION = 1
WORK_PACKAGE = "WP-9315"
SLICE = "15C"

BASELINE_MODE = "baseline"
EXECUTION_MODES: tuple[str, ...] = (
    "baseline",
    "sequential_reuse",
    "resident_pair",
    "parallel_independent",
)
BACKENDS: tuple[str, ...] = ("simulated", "live")
TOPOLOGIES: tuple[str, ...] = ("single", "dual_gpu", "lan")


# --------------------------------------------------------------------------- #
# Frozen registry: tasks, seeds, budgets, expected results, timing model
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class FrozenTask:
    """One frozen benchmark task (WP-9315 Slice 15C requirement 2)."""

    task_id: str
    prompt: str
    seed: int
    max_tokens: int
    max_cost_usd: float
    deadline_s: float
    expected_marker: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "prompt": self.prompt,
            "seed": self.seed,
            "max_tokens": self.max_tokens,
            "max_cost_usd": self.max_cost_usd,
            "deadline_s": self.deadline_s,
            "expected_marker": self.expected_marker,
        }


# Every prompt carries its expected-result marker instruction so the same
# frozen task verifies identically in simulated and live backends.
FROZEN_TASKS: tuple[FrozenTask, ...] = (
    FrozenTask(
        task_id="t1_code_fix",
        prompt=("Fix the off-by-one boundary error in the chunker and append "
                "the token TASK_T1_DONE at the very end of your answer."),
        seed=9315001,
        max_tokens=512,
        max_cost_usd=0.05,
        deadline_s=120.0,
        expected_marker="TASK_T1_DONE",
    ),
    FrozenTask(
        task_id="t2_readonly_research",
        prompt=("Investigate the lease-manager call graph and summarize the "
                "findings, appending the token TASK_T2_DONE at the very end "
                "of your answer."),
        seed=9315002,
        max_tokens=512,
        max_cost_usd=0.05,
        deadline_s=120.0,
        expected_marker="TASK_T2_DONE",
    ),
    FrozenTask(
        task_id="t3_verify_patch",
        prompt=("Verify the combined patch from the staging worktree and "
                "report PASS or FAIL, appending the token TASK_T3_DONE at "
                "the very end of your answer."),
        seed=9315003,
        max_tokens=512,
        max_cost_usd=0.05,
        deadline_s=120.0,
        expected_marker="TASK_T3_DONE",
    ),
)

# Frozen simulated timing model (seconds). The parent does the whole task in
# ``task_time_s``; a delegated task splits into two half-size stages, so
# per-stage compute is ``stage_task_time_s``. Load/swap/queue latencies are
# the calibrated hardware prices fed to the real planner.
FROZEN_TIMING: dict[str, float] = {
    "task_time_s": 24.0,
    "stage_task_time_s": 12.0,
    "load_latency_s": 5.0,
    "swap_latency_s": 2.0,
    "queue_s": 0.5,
}

# Frozen simulated outcome model. Correction/verification outcomes are
# TASK-level properties of the frozen seed -- identical across modes for the
# same (task, repeat) -- so ``corrections_delta`` measures what delegation
# adds, not noise from the mode. Live backends measure real outcomes instead.
FROZEN_OUTCOME: dict[str, float] = {
    "failed_prob": 0.02,     # uncorrectable failure -> lost work
    "corrected_prob": 0.10,  # first attempt needs one correction -> verified
    "max_retries": 1,
}

# Frozen simulated foreground latency ranges (ms) per mode: the base probe
# plus delegation interference (parallel modes contend more with the
# foreground user).
FROZEN_FOREGROUND_MS: dict[str, tuple[float, float]] = {
    "baseline": (5.0, 25.0),
    "sequential_reuse": (5.0, 30.0),
    "resident_pair": (5.0, 45.0),
    "parallel_independent": (5.0, 60.0),
}

# Live-backend retry budget for a missing expected marker (one correction).
MAX_LIVE_RETRIES = 1

# Mode worker placements (frozen). Roles are identical across delegation
# modes; only placement (profile/dependency) differs.
#   worker: (worker_id, profile, role, depends_on)
MODE_PLACEMENT: dict[str, tuple[tuple[str, str, str, tuple[str, ...]], ...]] = {
    "baseline": (),
    "sequential_reuse": (
        ("w1", "resident", "explore", ()),
        ("w2", "resident", "verifier", ("w1",)),
    ),
    "resident_pair": (
        ("w1", "specialist_a", "explore", ()),
        ("w2", "specialist_b", "verifier", ()),
    ),
    "parallel_independent": (
        ("w1", "specialist_a", "explore", ()),
        ("w2", "specialist_b", "verifier", ()),
    ),
}


def registry_sha256(tasks: Sequence[FrozenTask] = FROZEN_TASKS) -> str:
    """Stable content hash of the frozen task registry."""
    blob = json.dumps([t.to_dict() for t in tasks], sort_keys=True,
                      separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- #
# Benchmark configuration per topology
# --------------------------------------------------------------------------- #


def build_cfg(topology: str = "single", *, base_url: str = "",
              model: str = "resident-9b",
              mutator: Callable[[Any], None] | None = None) -> Any:
    """Build the frozen benchmark ``Config`` for a hardware topology.

    ``single``   one loopback endpoint, one GPU (or unknown) -- the default
                 on a normal dev machine and in CI.
    ``dual_gpu`` two loopback servers pinned to distinct explicit GPUs.
    ``lan``      two independent LAN endpoints.

    ``mutator`` lets callers/tests bend the config (e.g. to force policy
    failures); the harness itself never mutates after building.
    """
    from pedacito.config import Config

    if topology not in TOPOLOGIES:
        raise ValueError(f"unknown topology {topology!r}; "
                         f"expected one of {TOPOLOGIES}")
    cfg = Config()
    if topology == "single":
        url = base_url or "http://127.0.0.1:8080/v1"
        cfg.base_url = url
        cfg.model = model
        cfg.profiles = {
            "resident": {"model": model, "base_url": url},
            "specialist_a": {"model": "spec-a-4b", "base_url": url},
            "specialist_b": {"model": "spec-b-4b", "base_url": url},
        }
    elif topology == "dual_gpu":
        url_a = base_url or "http://127.0.0.1:8080/v1"
        url_b = "http://127.0.0.1:8081/v1"
        cfg.base_url = url_a
        cfg.model = model
        cfg.gpu_devices = {url_a: "gpu0", url_b: "gpu1"}
        cfg.profiles = {
            "resident": {"model": model, "base_url": url_a},
            "specialist_a": {"model": "spec-a-4b", "base_url": url_a,
                             "gpu_device": "gpu0"},
            "specialist_b": {"model": "spec-b-4b", "base_url": url_b,
                             "gpu_device": "gpu1"},
        }
    else:  # lan
        url_a = base_url or "http://192.168.50.10:8080/v1"
        url_b = "http://192.168.50.11:8080/v1"
        cfg.base_url = url_a
        cfg.model = model
        cfg.profiles = {
            "resident": {"model": model, "base_url": url_a},
            "specialist_a": {"model": "spec-a-4b", "base_url": url_a},
            "specialist_b": {"model": "spec-b-4b", "base_url": url_b},
        }
    cfg.allow_subagents = True
    cfg.allow_write = True
    cfg.permission_mode = "workspace-write"
    cfg.max_concurrency = 1
    cfg.auto_route_allow_hosted = False
    cfg.subagent_max_parallel = 3
    cfg.log_events = False
    cfg.log_sessions = False
    if mutator is not None:
        mutator(cfg)
    return cfg


def _profile_endpoint(cfg: Any, profile: str) -> tuple[str, str]:
    body = (getattr(cfg, "profiles", None) or {}).get(profile) or {}
    url = str(body.get("base_url") or getattr(cfg, "base_url", "") or "")
    model = str(body.get("model") or profile)
    return url, model


def _mode_workers(cfg: Any, mode: str, task: FrozenTask) -> list[dict[str, Any]]:
    workers: list[dict[str, Any]] = []
    for worker_id, profile, role, depends in MODE_PLACEMENT[mode]:
        url, model = _profile_endpoint(cfg, profile)
        workers.append({
            "worker_id": worker_id,
            "role": role,
            "profile": profile,
            "model_id": model,
            "base_url": url,
            "brief": task.prompt,
            "depends_on": list(depends),
        })
    return workers


def _mode_resident_models(cfg: Any, mode: str) -> list[tuple[str, str]]:
    """Frozen residency assumption per mode (pricing input).

    ``sequential_reuse`` relies on the parent model staying resident (the
    planner adds the parent automatically). ``resident_pair`` prices the two
    specialists as ALREADY loaded. ``parallel_independent`` prices cold loads
    onto independent devices.
    """
    if mode == "resident_pair":
        out: list[tuple[str, str]] = []
        for _wid, profile, _role, _dep in MODE_PLACEMENT[mode]:
            url, model = _profile_endpoint(cfg, profile)
            pair = (url, model)
            if pair not in out:
                out.append(pair)
        return out
    return []


def _mode_task_time(mode: str) -> float:
    if mode == BASELINE_MODE:
        return float(FROZEN_TIMING["task_time_s"])
    return float(FROZEN_TIMING["stage_task_time_s"])


# --------------------------------------------------------------------------- #
# Mode gating: real plan validation + real hardware capacity planning
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class ModeGate:
    """Per-mode gate result: tested, or explicitly not_tested/policy_denied."""

    mode: str
    status: str  # "tested" | "not_tested" | "policy_denied"
    reason: str = ""
    reason_code: str = ""
    option: Any = None
    plan_issues: tuple[Any, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "mode": self.mode,
            "status": self.status,
            "reason": self.reason,
            "reason_code": self.reason_code,
        }
        if self.option is not None:
            out["option"] = self.option.to_dict()
        if self.plan_issues:
            out["plan_issues"] = [i.to_dict() for i in self.plan_issues]
        return out


def gate_mode(cfg: Any, mode: str, task: FrozenTask,
              parent_res: Any) -> ModeGate:
    """Gate one mode with the REAL planner; never assume unverified topology."""
    if mode == BASELINE_MODE:
        return ModeGate(mode=mode, status="tested")

    workers = _mode_workers(cfg, mode, task)
    plan = dp.build_delegation_plan(cfg, task.prompt, workers=workers,
                                    parent_ref="resident")
    if not plan.valid:
        blocking = tuple(i for i in plan.issues if i.blocking)
        return ModeGate(
            mode=mode, status="policy_denied",
            reason="; ".join(i.message for i in blocking)[:300],
            reason_code=";".join(sorted({i.code for i in blocking}))[:120],
            plan_issues=plan.issues)

    decision = dp.plan_hardware_schedule(
        cfg, workers, parent=parent_res,
        resident_models=_mode_resident_models(cfg, mode),
        task_time_s=_mode_task_time(mode),
        load_latency_s=float(FROZEN_TIMING["load_latency_s"]),
        swap_latency_s=float(FROZEN_TIMING["swap_latency_s"]),
        queue_s=float(FROZEN_TIMING["queue_s"]),
        verified_rate=1.0,
    )
    if mode == "sequential_reuse":
        option = decision.option("sequential_reuse")
    elif mode == "resident_pair":
        option = decision.option("resident_pair")
    else:
        option = next((o for o in decision.options
                       if o.mode.startswith("parallel_")), None)
    if option is None or not option.allowed:
        reason = getattr(option, "reason", "") if option else ""
        code = getattr(option, "reason_code", "") if option else ""
        return ModeGate(
            mode=mode, status="not_tested",
            reason=reason or (decision.capacity.parallel_reason
                              if decision.capacity else
                              "mode unavailable on this hardware"),
            reason_code=code or "no_independent_capacity")
    return ModeGate(mode=mode, status="tested", option=option,
                    reason=option.reason, reason_code=option.reason_code)


# --------------------------------------------------------------------------- #
# Run samples & statistics
# --------------------------------------------------------------------------- #


@dataclass
class RunSample:
    """One (task, mode, repeat) measurement."""

    task_id: str
    mode: str
    rep: int
    backend: str
    status: str  # done | failed | policy_denied | not_tested
    wall_s: float = 0.0
    verified: bool = False
    corrections: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0
    foreground_ms: float | None = None
    lost_work: bool = False
    policy_failures: int = 0
    reason: str = ""
    reason_code: str = ""

    EXECUTED = ("done", "failed")

    @property
    def executed(self) -> bool:
        return self.status in self.EXECUTED

    def throughput_tasks_per_hour(self) -> float:
        if not self.executed or self.wall_s <= 0.0:
            return 0.0
        return (3600.0 if self.verified else 0.0) / self.wall_s

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "mode": self.mode,
            "rep": self.rep,
            "backend": self.backend,
            "status": self.status,
            "wall_s": round(self.wall_s, 6),
            "verified": self.verified,
            "corrections": self.corrections,
            "tokens_in": self.tokens_in,
            "tokens_out": self.tokens_out,
            "cost_usd": round(self.cost_usd, 6),
            "foreground_ms": (None if self.foreground_ms is None
                              else round(self.foreground_ms, 3)),
            "lost_work": self.lost_work,
            "policy_failures": self.policy_failures,
            "reason": self.reason,
            "reason_code": self.reason_code,
            "throughput_tasks_per_hour": round(
                self.throughput_tasks_per_hour(), 3),
        }


def _percentile(ordered: list[float], p: float) -> float:
    if not ordered:
        return 0.0
    k = (len(ordered) - 1) * (p / 100.0)
    lo = int(k)
    hi = min(lo + 1, len(ordered) - 1)
    frac = k - lo
    return ordered[lo] + (ordered[hi] - ordered[lo]) * frac


def _dispersion(values: Sequence[float]) -> dict[str, Any]:
    vals = [float(v) for v in values]
    n = len(vals)
    if n == 0:
        return {"count": 0, "mean": 0.0, "std": 0.0, "min": 0.0,
                "p50": 0.0, "p95": 0.0, "max": 0.0}
    ordered = sorted(vals)
    std = statistics.stdev(vals) if n > 1 else 0.0
    return {
        "count": n,
        "mean": round(statistics.fmean(vals), 6),
        "std": round(std, 6),
        "min": round(ordered[0], 6),
        "p50": round(_percentile(ordered, 50), 6),
        "p95": round(_percentile(ordered, 95), 6),
        "max": round(ordered[-1], 6),
    }


def _summarize_mode_task(samples: Sequence[RunSample]) -> dict[str, Any]:
    executed = [s for s in samples if s.executed]
    walls = [s.wall_s for s in executed]
    verified = sum(1 for s in executed if s.verified)
    total_wall = sum(walls)
    fg = [s.foreground_ms for s in executed if s.foreground_ms is not None]
    ordered_fg = sorted(fg)
    return {
        "sample_size": len(samples),
        "n": len(executed),
        "wall_s": _dispersion(walls),
        "corrections_total": sum(s.corrections for s in executed),
        "verified": verified,
        "lost_work": sum(1 for s in executed if s.lost_work),
        "policy_failures": sum(s.policy_failures for s in samples),
        "tokens_in_total": sum(s.tokens_in for s in executed),
        "tokens_out_total": sum(s.tokens_out for s in executed),
        "cost_usd_total": round(sum(s.cost_usd for s in executed), 6),
        "throughput_tasks_per_hour": (
            round(verified / total_wall * 3600.0, 3)
            if total_wall > 0 else 0.0),
        "foreground_p95_ms": (
            round(_percentile(ordered_fg, 95), 3) if ordered_fg else None),
    }


def _sample_key(samples: Sequence[RunSample], task_id: str, mode: str,
                rep: int) -> RunSample | None:
    for s in samples:
        if s.task_id == task_id and s.mode == mode and s.rep == rep:
            return s
    return None


def _compare_to_baseline(samples: Sequence[RunSample],
                         tasks: Sequence[FrozenTask], repeats: int,
                         modes: Sequence[str]) -> dict[str, Any]:
    """Paired per-(task, repeat) comparison of each mode against baseline."""
    comparison: dict[str, Any] = {}
    for mode in modes:
        if mode == BASELINE_MODE:
            continue
        gains: list[float] = []
        cand_executed = [s for s in samples
                         if s.mode == mode and s.executed]
        base_executed = [s for s in samples
                         if s.mode == BASELINE_MODE and s.executed]
        for task in tasks:
            for rep in range(repeats):
                base = _sample_key(samples, task.task_id, BASELINE_MODE, rep)
                cand = _sample_key(samples, task.task_id, mode, rep)
                if base is None or cand is None:
                    continue
                if not base.executed or not cand.executed:
                    continue
                if base.verified and cand.verified and cand.wall_s > 0.0:
                    gains.append(base.wall_s / cand.wall_s)
                else:
                    gains.append(0.0)
        cand_fg = sorted(s.foreground_ms for s in cand_executed
                         if s.foreground_ms is not None)
        cand_wall = sum(s.wall_s for s in cand_executed)
        cand_verified = sum(1 for s in cand_executed if s.verified)
        base_wall = sum(s.wall_s for s in base_executed)
        base_verified = sum(1 for s in base_executed if s.verified)
        comparison[mode] = {
            "paired_n": len(gains),
            "throughput_gain_mean": (round(statistics.fmean(gains), 6)
                                     if gains else 0.0),
            "throughput_gain_repeatable": bool(gains)
            and all(g >= 1.0 for g in gains),
            "corrections_delta": (
                sum(s.corrections for s in cand_executed)
                - sum(s.corrections for s in base_executed)),
            "lost_work": sum(1 for s in cand_executed if s.lost_work),
            "policy_failures": sum(s.policy_failures for s in samples
                                   if s.mode == mode),
            "foreground_p95_ms": (round(_percentile(cand_fg, 95), 3)
                                  if cand_fg else None),
            "throughput_tasks_per_hour": (
                round(cand_verified / cand_wall * 3600.0, 3)
                if cand_wall > 0 else 0.0),
            "baseline_throughput_tasks_per_hour": (
                round(base_verified / base_wall * 3600.0, 3)
                if base_wall > 0 else 0.0),
        }
    return comparison


# --------------------------------------------------------------------------- #
# Simulated backend (deterministic, seeded, pricing-driven)
# --------------------------------------------------------------------------- #


def run_simulated(task: FrozenTask, mode: str, rep: int, gate: ModeGate,
                  backend: str = "simulated") -> RunSample:
    """One deterministic simulated run consuming the real priced option."""
    if gate.status != "tested":
        return RunSample(
            task_id=task.task_id, mode=mode, rep=rep, backend=backend,
            status="policy_denied" if gate.status == "policy_denied"
            else "not_tested",
            policy_failures=1 if gate.status == "policy_denied" else 0,
            reason=gate.reason, reason_code=gate.reason_code)

    # Task-level frozen outcome (identical across modes for this task+rep).
    rng_out = random.Random(f"outcome|{task.seed}|{rep}")
    u = rng_out.random()
    if u < float(FROZEN_OUTCOME["failed_prob"]):
        verified, corrections, lost = False, int(FROZEN_OUTCOME["max_retries"]), True
    elif u < float(FROZEN_OUTCOME["failed_prob"]) + float(FROZEN_OUTCOME["corrected_prob"]):
        verified, corrections, lost = True, 1, False
    else:
        verified, corrections, lost = True, 0, False

    # Wall latency from the REAL planner pricing + seeded jitter.
    if mode == BASELINE_MODE:
        est = float(FROZEN_TIMING["task_time_s"])
    else:
        est = float(gate.option.estimated_seconds)
    rng_j = random.Random(f"jitter|{task.seed}|{mode}|{rep}")
    wall_s = max(0.05, est * (1.0 + rng_j.uniform(-0.02, 0.06)))

    # Foreground probe latency: base range + mode interference.
    lo, hi = FROZEN_FOREGROUND_MS.get(mode, (5.0, 25.0))
    rng_fg = random.Random(f"fg|{task.seed}|{rep}|{mode}")
    foreground_ms = rng_fg.uniform(lo, hi)

    # Token usage within the frozen per-task budget.
    rng_t = random.Random(f"tokens|{task.seed}|{mode}|{rep}")
    n_calls = max(1, len(MODE_PLACEMENT[mode]))
    if mode == BASELINE_MODE:
        tokens_in = rng_t.randint(600, 1200)
        tokens_out = rng_t.randint(100, 400)
    else:
        tokens_in = sum(rng_t.randint(300, 600) for _ in range(n_calls))
        tokens_out = sum(rng_t.randint(100, 250) for _ in range(n_calls))

    status = "done"
    reason = ""
    if tokens_out > task.max_tokens or wall_s > task.deadline_s:
        status = "failed"
        lost = True
        reason = "frozen budget exceeded"
    elif lost:
        status = "failed"
        reason = "simulated uncorrectable failure (lost work)"
    return RunSample(
        task_id=task.task_id, mode=mode, rep=rep, backend=backend,
        status=status, wall_s=wall_s, verified=verified,
        corrections=corrections, tokens_in=tokens_in, tokens_out=tokens_out,
        cost_usd=0.0, foreground_ms=foreground_ms, lost_work=lost,
        reason=reason)


# --------------------------------------------------------------------------- #
# Live backend (real endpoint, real SubagentScheduler for delegation modes)
# --------------------------------------------------------------------------- #


class LiveChatClient:
    """Minimal OpenAI-compatible chat client (stdlib urllib only).

    Carries a ``cfg`` namespace (base_url/model) so the real
    ``SubagentScheduler`` can derive the parent model key, KV/unload seams
    and child derivations exactly like a production client.
    """

    def __init__(self, base_url: str, model: str, *, api_key: str = "",
                 timeout_s: float = 60.0) -> None:
        from types import SimpleNamespace
        self.base_url = str(base_url or "").rstrip("/")
        self.model = str(model or "")
        self.api_key = str(api_key or "")
        self.timeout_s = float(timeout_s)
        self.cfg = SimpleNamespace(
            base_url=self.base_url, model=self.model, provider="",
            max_concurrency=1, max_output_tokens=512)

    def chat(self, messages: Sequence[Mapping[str, str]],
             max_tokens: int = 512) -> dict[str, Any]:
        url = self.base_url + "/chat/completions"
        body = {
            "model": self.model,
            "messages": [dict(m) for m in messages],
            "max_tokens": int(max_tokens),
            "stream": False,
        }
        headers = {"Content-Type": "application/json",
                   "Accept": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        req = urllib.request.Request(
            url, data=json.dumps(body).encode("utf-8"), headers=headers,
            method="POST")
        t0 = time.perf_counter()
        with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        latency = max(0.0, time.perf_counter() - t0)
        choices = payload.get("choices") or []
        content = ""
        if choices and isinstance(choices[0], Mapping):
            content = str((choices[0].get("message") or {}).get("content") or "")
        usage = payload.get("usage") or {}
        return {
            "content": content,
            "latency_s": latency,
            "tokens_in": int(usage.get("prompt_tokens") or 0),
            "tokens_out": int(usage.get("completion_tokens") or 0),
        }


def _make_client_cache(api_key: str, timeout_s: float) -> Callable[..., LiveChatClient]:
    cache: dict[tuple[str, str], LiveChatClient] = {}

    def get(url: str, model: str) -> LiveChatClient:
        key = (str(url or ""), str(model or ""))
        client = cache.get(key)
        if client is None:
            client = LiveChatClient(key[0], key[1], api_key=api_key,
                                    timeout_s=timeout_s)
            cache[key] = client
        return client

    return get


def run_live_baseline(task: FrozenTask, rep: int, client: LiveChatClient) -> RunSample:
    """One real parent-model run of the frozen task (no delegation)."""
    messages = [
        {"role": "system",
         "content": "You are the parent coding agent handling the whole task."},
        {"role": "user", "content": task.prompt},
    ]
    corrections = 0
    content = ""
    tokens_in = tokens_out = 0
    t0 = time.perf_counter()
    error = ""
    try:
        for _attempt in range(1 + MAX_LIVE_RETRIES):
            res = client.chat(messages, max_tokens=task.max_tokens)
            content = res["content"]
            tokens_in += res["tokens_in"]
            tokens_out += res["tokens_out"]
            if task.expected_marker in content:
                break
            corrections += 1
    except Exception as exc:  # a failed call is a visible failure, not a crash
        error = f"{type(exc).__name__}: {exc}"[:300]
    wall_s = max(0.0, time.perf_counter() - t0)
    verified = bool(content) and task.expected_marker in content
    lost = (not verified) or tokens_out > task.max_tokens \
        or wall_s > task.deadline_s
    status = "done" if verified and not lost else "failed"
    reason = error or ("" if status == "done"
                       else "live run did not verify within frozen budget")
    return RunSample(
        task_id=task.task_id, mode=BASELINE_MODE, rep=rep, backend="live",
        status=status, wall_s=wall_s, verified=verified,
        corrections=corrections, tokens_in=tokens_in, tokens_out=tokens_out,
        cost_usd=0.0, foreground_ms=wall_s * 1000.0, lost_work=lost,
        reason=reason)


def run_live_delegation(task: FrozenTask, mode: str, rep: int, cfg: Any,
                        gate: ModeGate, work_root: Path,
                        client_get: Callable[..., LiveChatClient]) -> RunSample:
    """Drive the REAL SubagentScheduler over the gated mode placement."""
    from pedacito import leases, session_ctx, subagent

    run_dir = work_root / f"{task.task_id}__{mode}__r{rep}"
    run_dir.mkdir(parents=True, exist_ok=True)
    counters = {"corrections": 0, "tokens_in": 0, "tokens_out": 0}

    def runner(child_ctx: Any, spec: Any, evidence: Any = None) -> Any:
        child_cfg = getattr(child_ctx, "cfg", None)
        url = str(getattr(child_cfg, "base_url", "") or cfg.base_url)
        model = str(getattr(child_cfg, "model", "") or cfg.model)
        client = client_get(url, model)
        messages = [
            {"role": "system",
             "content": f"You are a {spec.role} delegation worker."},
            {"role": "user", "content": str(spec.brief or task.prompt)},
        ]
        content = ""
        try:
            for _attempt in range(1 + MAX_LIVE_RETRIES):
                res = client.chat(messages, max_tokens=task.max_tokens)
                content = res["content"]
                counters["tokens_in"] += res["tokens_in"]
                counters["tokens_out"] += res["tokens_out"]
                if task.expected_marker in content:
                    break
                counters["corrections"] += 1
        except Exception as exc:
            return subagent.SubagentOutcome(
                spec.role, getattr(child_ctx, "session_id", ""), False, "", [],
                status="failed", error=f"{type(exc).__name__}: {exc}"[:300])
        ok = bool(content) and task.expected_marker in content
        return subagent.SubagentOutcome(
            spec.role, getattr(child_ctx, "session_id", ""), ok, content, [],
            status="done" if ok else "failed",
            error="" if ok else "live worker output lacked the expected marker")

    mgr = leases.ModelLeaseManager()
    parent_client = client_get(str(cfg.base_url), str(cfg.model))
    parent_ctx = session_ctx.SessionContext(root=run_dir, cfg=cfg,
                                            mode="interactive")
    parent_ctx.client = parent_client
    lease = mgr.acquire("bench-parent", str(cfg.base_url), str(cfg.model),
                        cfg=cfg)
    parent_ctx.model_lease = lease

    specs = [
        subagent.SubagentSpec(
            role=role, brief=task.prompt, evidence_scope=(),
            profile=profile, depends_on=tuple(_dep), child_id=worker_id)
        for worker_id, profile, role, _dep in MODE_PLACEMENT[mode]
    ]
    lanes = max(1, len(gate.option.lanes)) if gate.option else 2
    sched = subagent.SubagentScheduler(
        parent_ctx, specs, runner=runner,
        client_factory=lambda child_cfg, spec: client_get(
            str(getattr(child_cfg, "base_url", "") or cfg.base_url),
            str(getattr(child_cfg, "model", "") or cfg.model)),
        mgr=mgr, max_workers=max(1, lanes))
    t0 = time.perf_counter()
    try:
        result = sched.run()
    finally:
        try:
            lease.release()
        except Exception:
            pass
    wall_s = max(0.0, time.perf_counter() - t0)

    outcomes = list(result.outcomes)
    verified = bool(outcomes) and all(o.ok for o in outcomes)
    tel = result.telemetry or {}
    fg_stats = tel.get("foreground") or {}
    foreground_ms = float(fg_stats.get("p95_ms", 0.0) or 0.0) \
        if int(fg_stats.get("count", 0) or 0) > 0 else None
    tokens_out = counters["tokens_out"]
    lost = (not verified) or tokens_out > task.max_tokens \
        or wall_s > task.deadline_s
    status = "done" if verified and not lost else "failed"
    errors = [str(getattr(o, "error", "") or "") for o in outcomes
              if not getattr(o, "ok", False)]
    reason = ""
    if status == "failed":
        reason = "; ".join(e for e in errors if e)[:300] or \
            "live delegation did not verify within frozen budget"
    return RunSample(
        task_id=task.task_id, mode=mode, rep=rep, backend="live",
        status=status, wall_s=wall_s, verified=verified,
        corrections=counters["corrections"],
        tokens_in=counters["tokens_in"], tokens_out=tokens_out,
        cost_usd=0.0, foreground_ms=foreground_ms, lost_work=lost,
        reason=reason)


# --------------------------------------------------------------------------- #
# Benchmark driver
# --------------------------------------------------------------------------- #


def run_benchmark(
    *,
    topology: str = "single",
    backend: str = "simulated",
    repeats: int = 3,
    tasks: Sequence[FrozenTask] | None = None,
    base_url: str = "",
    model: str = "",
    api_key_env: str = "",
    timeout_s: float = 60.0,
    cfg_mutator: Callable[[Any], None] | None = None,
    work_root: Path | str | None = None,
    min_throughput_gain: float = dp.DEFAULT_MIN_THROUGHPUT_GAIN,
    foreground_budget_ms: float = dp.DEFAULT_FOREGROUND_BUDGET_MS,
    allow_simulated_evidence: bool = False,
) -> dict[str, Any]:
    """Run the frozen paired comparison and return the full JSON report."""
    import os

    if backend not in BACKENDS:
        raise ValueError(f"unknown backend {backend!r}; expected {BACKENDS}")
    if repeats < 1:
        raise ValueError("repeats must be >= 1")
    task_list = list(tasks) if tasks is not None else list(FROZEN_TASKS)
    if not task_list:
        raise ValueError("no tasks to benchmark")
    model = model or "resident-9b"
    cfg = build_cfg(topology, base_url=base_url, model=model,
                    mutator=cfg_mutator)
    parent_res, _parent_issues = dp.resolve_profile_ref(cfg, "resident")

    # Gate every mode per task with the real planner (validation is
    # deterministic and prompt-level).
    gates_by_task = {
        task.task_id: {mode: gate_mode(cfg, mode, task, parent_res)
                       for mode in EXECUTION_MODES}
        for task in task_list
    }

    # Representative hardware capacity (union of all delegation placements).
    union_workers: list[dict[str, Any]] = []
    for mode in EXECUTION_MODES:
        if mode == BASELINE_MODE:
            continue
        for w in _mode_workers(cfg, mode, task_list[0]):
            if w not in union_workers:
                union_workers.append(w)
    capacity = dp.detect_hardware_capacity(
        cfg, workers=union_workers, parent=parent_res).to_dict()

    own_work_root = work_root is None
    root = Path(work_root) if work_root is not None else Path(
        tempfile.mkdtemp(prefix="pdc_bench_deleg_"))
    root.mkdir(parents=True, exist_ok=True)
    api_key = os.environ.get(api_key_env, "") if api_key_env else ""
    client_get = _make_client_cache(api_key, timeout_s)

    samples: list[RunSample] = []
    try:
        # Paired runs: repeat-major, then task, then mode -- every repeat
        # pairs baseline with each testable mode on the same task.
        for rep in range(repeats):
            for task in task_list:
                for mode in EXECUTION_MODES:
                    gate = gates_by_task[task.task_id][mode]
                    if gate.status != "tested":
                        # Missing hardware / denied plan: mark explicitly,
                        # never silently skip or execute.
                        samples.append(run_simulated(
                            task, mode, rep, gate, backend=backend))
                    elif backend == "simulated":
                        samples.append(run_simulated(task, mode, rep, gate))
                    elif mode == BASELINE_MODE:
                        samples.append(run_live_baseline(
                            task, rep,
                            client_get(str(cfg.base_url), str(cfg.model))))
                    else:
                        samples.append(run_live_delegation(
                            task, mode, rep, cfg, gate, root, client_get))
    finally:
        if own_work_root:
            shutil.rmtree(root, ignore_errors=True)

    # Summaries per (mode, task).
    per_mode_task: dict[str, Any] = {}
    for mode in EXECUTION_MODES:
        for task in task_list:
            task_samples = [s for s in samples
                            if s.mode == mode and s.task_id == task.task_id]
            if not task_samples:
                continue
            per_mode_task[f"{mode}/{task.task_id}"] = _summarize_mode_task(
                task_samples)

    comparison = _compare_to_baseline(samples, task_list, repeats,
                                      EXECUTION_MODES)
    policy_failures_total = sum(s.policy_failures for s in samples)

    hardware_modes = []
    for mode in EXECUTION_MODES:
        rows = [gates_by_task[t.task_id][mode].to_dict() for t in task_list]
        statuses = {r["status"] for r in rows}
        first = rows[0]
        hardware_modes.append({
            "mode": mode,
            "status": first["status"] if len(statuses) == 1 else
            ("tested" if "tested" in statuses else
             "policy_denied" if "policy_denied" in statuses else "not_tested"),
            "reason": first["reason"],
            "reason_code": first["reason_code"],
            "per_task_status": {t.task_id: r["status"]
                                for t, r in zip(task_list, rows)},
            "option": first.get("option"),
        })

    report: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "work_package": WORK_PACKAGE,
        "slice": SLICE,
        "backend": backend,
        "topology": topology,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "frozen": {
            "registry_sha256": registry_sha256(task_list),
            "tasks": [t.to_dict() for t in task_list],
            "repeats": repeats,
            "timing_model": dict(FROZEN_TIMING),
            "outcome_model": dict(FROZEN_OUTCOME),
            "foreground_model_ms": {k: list(v)
                                    for k, v in FROZEN_FOREGROUND_MS.items()},
            "budgets": "frozen per task in the registry (max_tokens, "
                       "max_cost_usd, deadline_s)",
        },
        "hardware": {
            "topology": topology,
            "capacity": capacity,
            "modes": hardware_modes,
        },
        "samples": [s.to_dict() for s in samples],
        "summary": {
            "per_mode_task": per_mode_task,
            "comparison": comparison,
            "policy_failures_total": policy_failures_total,
            "sample_count": len(samples),
        },
    }
    decision = dp.evaluate_delegation_default_policy(
        report, min_throughput_gain=min_throughput_gain,
        foreground_budget_ms=foreground_budget_ms,
        allow_simulated_evidence=allow_simulated_evidence)
    report["policy"] = decision.to_dict()
    return report


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def _print_human(report: Mapping[str, Any]) -> None:
    print(f"WP-{WORK_PACKAGE.split('-')[1]} slice {SLICE} delegation vs "
          f"baseline comparison (backend={report['backend']}, "
          f"topology={report['topology']})")
    print(f"frozen registry sha256: {report['frozen']['registry_sha256']}")
    print()
    print(f"{'mode':<22} {'status':<14} {'n':>3} {'wall mean s':>12} "
          f"{'p95 s':>8} {'corr':>5} {'tasks/h':>10} {'gain':>6}")
    comparison = report["summary"]["comparison"]
    per_mode = report["summary"]["per_mode_task"]
    for row in report["hardware"]["modes"]:
        mode = row["mode"]
        status = row["status"]
        if status != "tested":
            print(f"{mode:<22} {status:<14} {'-':>3} {'-':>12} {'-':>8} "
                  f"{'-':>5} {'-':>10} {'-':>6}   {row['reason'][:60]}")
            continue
        keys = [k for k in per_mode if k.startswith(mode + "/")]
        n = sum(int(per_mode[k]["n"]) for k in keys)
        walls = [per_mode[k]["wall_s"]["mean"] for k in keys if per_mode[k]["n"]]
        wall_mean = statistics.fmean(walls) if walls else 0.0
        p95s = [per_mode[k]["wall_s"]["p95"] for k in keys if per_mode[k]["n"]]
        wall_p95 = max(p95s) if p95s else 0.0
        corr = sum(int(per_mode[k]["corrections_total"]) for k in keys)
        tput = statistics.fmean(
            [float(per_mode[k]["throughput_tasks_per_hour"]) for k in keys]
        ) if keys else 0.0
        gain = float(comparison.get(mode, {}).get("throughput_gain_mean", 0.0))
        print(f"{mode:<22} {status:<14} {n:>3} {wall_mean:>12.3f} "
              f"{wall_p95:>8.3f} {corr:>5} {tput:>10.1f} {gain:>6.2f}")
    print()
    policy = report["policy"]
    verdict = "ENABLED" if policy["enabled"] else "BASELINE (safe default)"
    print(f"default policy: {verdict}"
          + (f" -> mode '{policy['mode']}'" if policy["enabled"] else ""))
    for reason in policy.get("reasons", ()):
        print(f"  - {reason}")
    for crit in policy.get("criteria", ()):
        mark = "pass" if crit["passed"] else "FAIL"
        print(f"  [{mark}] {crit['name']}: {crit['detail']}")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="WP-9315 Slice 15C: delegation vs baseline comparison "
                    "with the safe-default policy gate.")
    parser.add_argument("--topology", choices=TOPOLOGIES, default="single",
                        help="hardware topology to price/gate against "
                             "(default: single)")
    parser.add_argument("--backend", choices=BACKENDS, default="simulated",
                        help="simulated = deterministic pricing-driven model; "
                             "live = real endpoint via --base-url")
    parser.add_argument("--repeats", type=int, default=3,
                        help="paired repeats per task (default: 3)")
    parser.add_argument("--tasks", default="",
                        help="comma-separated frozen task ids (default: all)")
    parser.add_argument("--base-url", default="",
                        help="live backend: OpenAI-compatible base URL")
    parser.add_argument("--model", default="",
                        help="live backend: parent model id")
    parser.add_argument("--api-key-env", default="",
                        help="live backend: env var holding the API key")
    parser.add_argument("--timeout-s", type=float, default=60.0,
                        help="live backend: per-request timeout seconds")
    parser.add_argument("--min-throughput-gain", type=float,
                        default=dp.DEFAULT_MIN_THROUGHPUT_GAIN,
                        help="policy: mean throughput gain required "
                             "(default: %(default)s)")
    parser.add_argument("--foreground-budget-ms", type=float,
                        default=dp.DEFAULT_FOREGROUND_BUDGET_MS,
                        help="policy: foreground p95 budget ms "
                             "(default: %(default)s)")
    parser.add_argument("--allow-simulated-evidence", action="store_true",
                        help="policy: evaluate simulated reports anyway "
                             "(informational; default keeps the safe "
                             "baseline on simulated evidence)")
    parser.add_argument("--out", default="",
                        help="write the JSON report to this path")
    parser.add_argument("--json", action="store_true",
                        help="print the full JSON report")
    args = parser.parse_args(argv)

    task_list = list(FROZEN_TASKS)
    if args.tasks:
        wanted = {t.strip() for t in args.tasks.split(",") if t.strip()}
        task_list = [t for t in task_list if t.task_id in wanted]
        if not task_list:
            parser.error(f"no frozen tasks match --tasks {args.tasks!r}")

    if args.backend == "live" and not args.base_url:
        parser.error("--backend live requires --base-url")

    report = run_benchmark(
        topology=args.topology,
        backend=args.backend,
        repeats=args.repeats,
        tasks=task_list,
        base_url=args.base_url,
        model=args.model,
        api_key_env=args.api_key_env,
        timeout_s=args.timeout_s,
        min_throughput_gain=args.min_throughput_gain,
        foreground_budget_ms=args.foreground_budget_ms,
        allow_simulated_evidence=args.allow_simulated_evidence,
    )

    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, indent=2, sort_keys=True),
                            encoding="utf-8")
        if not args.json:
            print(f"report written to {out_path}")
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        _print_human(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())