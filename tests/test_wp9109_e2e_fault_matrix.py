"""WP-9109 (Task 9I): End-to-End Local Single-GPU Delegation & Fault Matrix.

Deterministic, 100% offline verification of the complete M9 integration:
1. 27B -> unload -> 9B general worker (edits & runs real tests in carried-over
   dirty worktree) -> unload -> 27B reloads & consumes patch+test evidence ->
   unload -> 14B verifier (checks candidate, NOT stale HEAD!) -> unload -> 27B
   resumes, presents review/apply, and byte-accurate Undo preserves pre-existing
   user staged+unstaged edits. Tested for BOTH kv_cache_persist=True and False.
2. 35B same-model max_concurrency=1 delegation with 0 unloads and 0 deadlock.
3. Failure recovery matrix:
   - Unload veto (child never loads, parent lease cleanly reclaimed)
   - Child OOM/load failure cleanly reloading parent
   - Parent reload failure preserving child results + retry of reload alone
     (0 cloud fallback, 0 child re-runs, 0 leaked leases)
   - cancel_event mid-swap & mid-child leaking 0 leases/worktrees
   - Competing sibling tab waiting cleanly without stealing GPU mid-handoff
   - auto_route_allow_hosted=False blocking hosted delegation with 0 egress
4. Production wiring checks:
   - pedacito/gui/jobs.py binds SessionContext.model_lease in run_task/run_auto
     and releases the live (potentially resumed) lease on exit.
   - pedacito/tools/execution.py emits structured subagent_step events and
     propagates parent_lease cleanly.
"""

from __future__ import annotations

import inspect
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from pedacito import events as events_mod
from pedacito import leases as leases_mod
from pedacito import llm as llm_mod
from pedacito import session_ctx
from pedacito import subagent
from pedacito import subagent_patchback as sp
from pedacito.config import Config
from pedacito.gui import jobs as gui_jobs
from pedacito.index import Index
from pedacito.tools import execution as exec_tools


LOCAL_URL = "http://127.0.0.1:18080/v1"


# --------------------------------------------------------------------------- #
# Deterministic single-GPU server + git repo harness (zero network I/O)
# --------------------------------------------------------------------------- #


class _SingleGpuRig:
    """In-memory single-GPU residency recorder that enforces zero overlapping
    incompatible model loads and tracks every unload/load/KV/network event."""

    def __init__(self, initial_model: str) -> None:
        self.lock = threading.Lock()
        self.resident: str | None = initial_model
        self.timeline: list[tuple[str, str]] = [("loaded", initial_model)]
        self.overlaps: list[tuple[str, str]] = []
        self.kv_saves: list[str] = []
        self.kv_restores: list[str] = []
        self.unload_count = 0
        self.veto_unload = False
        self.fail_child_load: Exception | None = None
        self.fail_parent_reload_once = False
        self.parent_reload_failures = 0
        self.cancel_on_unload: threading.Event | None = None
        self.external_requests: list[str] = []

    def load(self, model: str) -> None:
        with self.lock:
            if self.resident is not None and self.resident != model:
                self.overlaps.append((self.resident, model))
                raise AssertionError(
                    f"Overlapping incompatible GPU residency: "
                    f"{self.resident!r} still loaded while loading {model!r}"
                )
            self.resident = model
            self.timeline.append(("loaded", model))

    def unload(self, model: str) -> str:
        if self.cancel_on_unload is not None:
            self.cancel_on_unload.set()
        with self.lock:
            if self.veto_unload:
                self.timeline.append(("unload_vetoed", model))
                return ""
            self.unload_count += 1
            if self.resident == model:
                self.resident = None
            self.timeline.append(("unloaded", model))
            return model


class _LocalModelClient:
    """Minimal deterministic client bound to `_SingleGpuRig`."""

    def __init__(self, rig: _SingleGpuRig, model: str, base_url: str = LOCAL_URL,
                 *, is_parent: bool = False) -> None:
        self.rig = rig
        self.model = model
        self.cfg = SimpleNamespace(
            model=model, base_url=base_url, provider="llamacpp",
            kv_cache_persist=False,
        )
        self.is_parent = is_parent
        self.site = ""
        self.usage = SimpleNamespace(prompt_tokens=120, completion_tokens=40, cost_usd=0.0)
        self.warmup_calls = 0

    def warmup(self) -> None:
        self.warmup_calls += 1
        if self.is_parent and self.rig.fail_parent_reload_once:
            self.rig.fail_parent_reload_once = False
            self.rig.parent_reload_failures += 1
            self.rig.timeline.append(("reload_failed", self.model))
            raise RuntimeError("CUDA OOM reloading parent model")
        self.rig.load(self.model)

    def save_slot_cache(self) -> bool:
        with self.rig.lock:
            self.rig.kv_saves.append(self.model)
            self.rig.timeline.append(("kv_saved", self.model))
        return True

    def restore_slot_cache(self) -> bool:
        with self.rig.lock:
            self.rig.kv_restores.append(self.model)
            self.rig.timeline.append(("kv_restored", self.model))
        return True


def _init_dirty_repo(tmp_path: Path) -> tuple[Path, dict[str, bytes], str, str]:
    """Create a real git repo with:
    - `calc.py` + `test_calc.py` (clean baseline: bug in `add_bonus`)
    - `user_notes.txt` carrying BOTH staged AND unstaged user edits
    - `untracked.txt` (untracked user file)
    """
    root = tmp_path / "repo"
    root.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.email", "dev@local.test"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "Local Dev"], cwd=root, check=True)

    (root / "calc.py").write_text(
        "def add_bonus(x: int) -> int:\n    return x\n",
        encoding="utf-8",
    )
    (root / "test_calc.py").write_text(
        "from calc import add_bonus\n\n"
        "def test_add_bonus():\n"
        "    assert add_bonus(10) == 15\n",
        encoding="utf-8",
    )
    (root / "user_notes.txt").write_text("base line\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "initial"], cwd=root, check=True)

    # Pre-existing user staged + unstaged edits on the SAME file + untracked file
    (root / "user_notes.txt").write_text("base line\nstaged edit\n", encoding="utf-8")
    subprocess.run(["git", "add", "user_notes.txt"], cwd=root, check=True)
    (root / "user_notes.txt").write_text(
        "base line\nstaged edit\nunstaged edit\n", encoding="utf-8"
    )
    (root / "untracked.txt").write_text("my scratchpad\n", encoding="utf-8")

    before_bytes = {
        "user_notes.txt": (root / "user_notes.txt").read_bytes(),
        "untracked.txt": (root / "untracked.txt").read_bytes(),
        "calc.py": (root / "calc.py").read_bytes(),
    }
    staged_before = subprocess.check_output(
        ["git", "diff", "--cached"], cwd=root, text=True, encoding="utf-8"
    )
    status_before = subprocess.check_output(
        ["git", "status", "--porcelain"], cwd=root, text=True, encoding="utf-8"
    )
    return root, before_bytes, staged_before, status_before


def _make_cfg(
    root: Path,
    *,
    model: str = "Qwen3-27B",
    kv_cache_persist: bool = False,
    allow_hosted: bool = False,
    local_only: bool = True,
) -> Config:
    cfg = Config()
    cfg.provider = "llamacpp"
    cfg.base_url = LOCAL_URL
    cfg.model = model
    cfg.active_profile = "qwen27"
    cfg.allow_subagents = True
    cfg.allow_write = True
    cfg.allow_shell = True
    cfg.local_only = local_only
    cfg.auto_route_allow_hosted = allow_hosted
    cfg.kv_cache_persist = kv_cache_persist
    cfg.review = False
    cfg.log_events = True
    cfg._root = str(root)
    cfg.profiles = {
        "qwen27": {
            "provider": "llamacpp",
            "base_url": LOCAL_URL,
            "model": "Qwen3-27B",
            "max_concurrency": 1,
        },
        "qwen9": {
            "provider": "llamacpp",
            "base_url": LOCAL_URL,
            "model": "Qwen3-9B",
            "max_concurrency": 1,
        },
        "qwen14": {
            "provider": "llamacpp",
            "base_url": LOCAL_URL,
            "model": "Qwen3-14B",
            "max_concurrency": 1,
        },
        "qwen35": {
            "provider": "llamacpp",
            "base_url": LOCAL_URL,
            "model": "Qwen3.5-35B-A3B",
            "max_concurrency": 1,
        },
        "hosted_cloud": {
            "provider": "openai",
            "base_url": "https://api.openai.com/v1",
            "model": "gpt-4.1-mini",
            "api_key": "sk-test-never-used",
        },
    }
    return cfg


def _make_mgr(tmp_path: Path) -> leases_mod.ModelLeaseManager:
    return leases_mod.ModelLeaseManager(
        cross_process=True,
        lease_dir=tmp_path / "leases",
    )


def _block_external_network(monkeypatch, rig: _SingleGpuRig) -> None:
    """Fail immediately if any code attempts an external HTTP connection."""
    import urllib.request

    def _forbid_urlopen(req, *a, **kw):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        if not any(h in url for h in ("127.0.0.1", "localhost", "::1")):
            rig.external_requests.append(url)
            raise AssertionError(f"Blocked external request in local-only run: {url}")
        raise AssertionError(f"Unexpected live HTTP call in offline test: {url}")

    monkeypatch.setattr(urllib.request, "urlopen", _forbid_urlopen)


# --------------------------------------------------------------------------- #
# 1. Full 27B -> 9B -> 27B -> 14B -> 27B E2E local-only ordering + Undo
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("kv_cache_persist", [True, False])
def test_e2e_27b_9b_27b_14b_27b_ordering_evidence_and_byte_accurate_undo(
    tmp_path, monkeypatch, kv_cache_persist
):
    root, before_bytes, staged_before, status_before = _init_dirty_repo(tmp_path)
    rig = _SingleGpuRig(initial_model="Qwen3-27B")
    _block_external_network(monkeypatch, rig)
    monkeypatch.setattr(
        llm_mod, "unload_model",
        lambda client, **kw: rig.unload(client.model),
    )

    cfg = _make_cfg(root, model="Qwen3-27B", kv_cache_persist=kv_cache_persist,
                    allow_hosted=False, local_only=True)
    idx = Index(root, [])
    mgr = _make_mgr(tmp_path)
    parent_client = _LocalModelClient(rig, "Qwen3-27B", is_parent=True)

    log = events_mod.EventLog(root, enabled=False)
    captured_events: list[tuple[str, dict]] = []
    log.listeners.append(lambda kind, fields: captured_events.append((kind, dict(fields))))
    bus = events_mod.SessionEventBus("ses_parent_27b", sink=log)

    parent_lease = mgr.acquire(
        "ses_parent_27b", LOCAL_URL, "Qwen3-27B", cfg=cfg
    )
    parent_ctx = session_ctx.SessionContext(
        session_id="ses_parent_27b",
        root=root,
        cfg=cfg,
        idx=idx,
        client=parent_client,
        event_bus=bus,
        model_lease=parent_lease,
        mode="interactive",
    )

    def _client_factory(child_cfg, spec):
        c = _LocalModelClient(rig, child_cfg.model)
        c.warmup()
        return c

    # --- Phase 1: 27B plans & delegates to 9B general worker ---
    parent_observed_evidence: dict[str, Any] = {}
    worker_test_output: list[str] = []

    def _worker_9b_runner(child_ctx, spec):
        assert rig.resident == "Qwen3-9B", f"expected 9B resident, got {rig.resident}"
        wt = Path(child_ctx.root)
        # Carried-over dirty user edits must be present in the worktree!
        assert (wt / "user_notes.txt").read_bytes() == before_bytes["user_notes.txt"]
        assert (wt / "untracked.txt").read_bytes() == before_bytes["untracked.txt"]

        # 9B fixes the bug in calc.py and runs real pytest inside the worktree
        (wt / "calc.py").write_text(
            "def add_bonus(x: int) -> int:\n    return x + 5\n",
            encoding="utf-8",
        )
        import os
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
        proc = subprocess.run(
            [sys.executable, "-B", "-m", "pytest", "-p", "no:cacheprovider", "test_calc.py", "-q"],
            cwd=wt, env=env, capture_output=True, text=True, encoding="utf-8", check=False,
        )
        worker_test_output.append(proc.stdout + proc.stderr)
        assert proc.returncode == 0, f"9B test run failed: {proc.stdout}\n{proc.stderr}"
        return subagent.SubagentOutcome(
            role="general",
            session_id=child_ctx.session_id,
            ok=True,
            digest=f"Fixed add_bonus to return x + 5. Test output: {proc.stdout.strip()}",
            spans=[],
            child_id=spec.child_id,
        )

    sched_9b = subagent.SubagentScheduler(
        parent_ctx,
        [subagent.SubagentSpec(
            role="general",
            brief="Fix add_bonus in calc.py so test_calc.py passes",
            evidence_scope=("calc.py",),
            profile="qwen9",
            child_id="w_9b",
        )],
        runner=_worker_9b_runner,
        client_factory=_client_factory,
        mgr=mgr,
        verify_eviction=lambda *a, **kw: True,
        run_id="run_27b_e2e",
    )
    res_9b = sched_9b.run()
    assert not res_9b.parent_reload_failed
    assert len(res_9b.outcomes) == 1 and res_9b.outcomes[0].ok
    out_9b = res_9b.outcomes[0]

    # 27B is now reloaded and consumes the actual patch + test evidence!
    assert rig.resident == "Qwen3-27B"
    assert parent_ctx.model_lease is not None
    assert out_9b.patch_result is not None and out_9b.patch_result.ok
    assert "calc.py" in out_9b.patch_result.applied
    assert "1 passed" in out_9b.digest
    parent_observed_evidence["diff_applied"] = out_9b.patch_result.applied
    parent_observed_evidence["digest"] = out_9b.digest
    assert (root / "calc.py").read_text(encoding="utf-8") == (
        "def add_bonus(x: int) -> int:\n    return x + 5\n"
    )
    # Pre-existing user staged+unstaged edits are untouched byte-for-byte
    assert (root / "user_notes.txt").read_bytes() == before_bytes["user_notes.txt"]
    assert (root / "untracked.txt").read_bytes() == before_bytes["untracked.txt"]

    # --- Phase 2: 27B consumes 9B evidence & directs 14B verifier on CANDIDATE ---
    verifier_seen_code: list[str] = []

    def _verifier_14b_runner(child_ctx, spec):
        assert rig.resident == "Qwen3-14B", f"expected 14B resident, got {rig.resident}"
        # Verifier MUST see the candidate edit (NOT stale HEAD)!
        candidate_text = (Path(child_ctx.root) / "calc.py").read_text(encoding="utf-8")
        verifier_seen_code.append(candidate_text)
        assert "return x + 5" in candidate_text, "Verifier saw stale HEAD instead of candidate!"
        # Verifier also verifies the brief carried the 9B evidence
        assert "1 passed" in spec.brief
        return subagent.SubagentOutcome(
            role="verifier",
            session_id=child_ctx.session_id,
            ok=True,
            digest="VERIFIED candidate calc.py returns x + 5 and matches 9B test evidence.",
            spans=[],
            child_id=spec.child_id,
            verifier_family="qwen14",
            cross_family=True,
        )

    sched_14b = subagent.SubagentScheduler(
        parent_ctx,
        [subagent.SubagentSpec(
            role="verifier",
            brief=(
                f"Verify candidate patch on {parent_observed_evidence['diff_applied']}: "
                f"{parent_observed_evidence['digest']}"
            ),
            profile="qwen14",
            child_id="v_14b",
        )],
        runner=_verifier_14b_runner,
        client_factory=_client_factory,
        mgr=mgr,
        verify_eviction=lambda *a, **kw: True,
        run_id="run_27b_e2e",
    )
    res_14b = sched_14b.run()
    assert not res_14b.parent_reload_failed
    assert len(res_14b.outcomes) == 1 and res_14b.outcomes[0].ok
    assert verifier_seen_code and "return x + 5" in verifier_seen_code[0]

    # --- Phase 3: 27B resumed; verify exact GPU residency sequence & KV behavior ---
    assert rig.resident == "Qwen3-27B"
    assert rig.overlaps == []
    assert rig.external_requests == []

    residency_seq = [
        (ev, m) for ev, m in rig.timeline if ev in ("loaded", "unloaded")
    ]
    assert residency_seq == [
        ("loaded", "Qwen3-27B"),
        ("unloaded", "Qwen3-27B"),
        ("loaded", "Qwen3-9B"),
        ("unloaded", "Qwen3-9B"),
        ("loaded", "Qwen3-27B"),
        ("unloaded", "Qwen3-27B"),
        ("loaded", "Qwen3-14B"),
        ("unloaded", "Qwen3-14B"),
        ("loaded", "Qwen3-27B"),
    ]

    if kv_cache_persist:
        assert rig.kv_saves == ["Qwen3-27B", "Qwen3-27B"]
        assert rig.kv_restores == ["Qwen3-27B", "Qwen3-27B"]
    else:
        assert rig.kv_saves == []
        assert rig.kv_restores == []

    swap_events = [f for k, f in captured_events if k == "subagent_swap"]
    assert any(e.get("to_state") == "PARENT_UNLOADED" and e.get("kv_saved") is kv_cache_persist
               for e in swap_events)
    assert any(e.get("to_state") == "ACTIVE" and e.get("kv_restored") is kv_cache_persist
               for e in swap_events)

    # --- Phase 4: Byte-accurate Undo restores starting staged+unstaged state ---
    import hashlib
    after_calc = (root / "calc.py").read_bytes()
    child_diff = sp.ChildDiff(
        changes=(
            sp.ChildChange(
                rel="calc.py",
                kind="modified",
                before_sha=hashlib.sha256(before_bytes["calc.py"]).hexdigest(),
                after_sha=hashlib.sha256(after_calc).hexdigest(),
                after_bytes=after_calc,
                before_bytes=before_bytes["calc.py"],
            ),
        )
    )
    rb = sp.rollback(root, child_diff)
    assert rb.ok and "calc.py" in rb.restored
    assert (root / "calc.py").read_bytes() == before_bytes["calc.py"]
    assert (root / "user_notes.txt").read_bytes() == before_bytes["user_notes.txt"]
    assert (root / "untracked.txt").read_bytes() == before_bytes["untracked.txt"]
    assert subprocess.check_output(["git", "diff", "--cached"], cwd=root, text=True, encoding="utf-8") == staged_before
    status_after = "\n".join(
        line for line in subprocess.check_output(
            ["git", "status", "--porcelain"], cwd=root, text=True, encoding="utf-8"
        ).splitlines()
        if not line.endswith(".pedacito/") and ".pedacito/" not in line
    )
    assert status_after == status_before.strip()

    # Clean release leaves 0 active leases
    parent_ctx.model_lease.release()
    assert mgr.snapshot()["active_leases"] == []


# --------------------------------------------------------------------------- #
# 2. 35B same-model max_concurrency=1 delegation (0 unloads, 0 deadlock)
# --------------------------------------------------------------------------- #


def test_e2e_35b_same_model_max_concurrency_1_zero_unloads_zero_deadlock(
    tmp_path, monkeypatch
):
    root, _, _, _ = _init_dirty_repo(tmp_path)
    rig = _SingleGpuRig(initial_model="Qwen3.5-35B-A3B")
    _block_external_network(monkeypatch, rig)
    monkeypatch.setattr(
        llm_mod, "unload_model",
        lambda client, **kw: rig.unload(client.model),
    )

    cfg = _make_cfg(root, model="Qwen3.5-35B-A3B", allow_hosted=False, local_only=True)
    cfg.active_profile = "qwen35"
    idx = Index(root, [])
    mgr = _make_mgr(tmp_path)
    parent_client = _LocalModelClient(rig, "Qwen3.5-35B-A3B", is_parent=True)

    # Acquire with max_concurrency=1 on the exact same model!
    parent_lease = mgr.acquire(
        "ses_parent_35b", LOCAL_URL, "Qwen3.5-35B-A3B", cfg=cfg
    )
    parent_ctx = session_ctx.SessionContext(
        session_id="ses_parent_35b",
        root=root,
        cfg=cfg,
        idx=idx,
        client=parent_client,
        model_lease=parent_lease,
        mode="interactive",
    )

    ran = []

    def _worker_35b(child_ctx, spec):
        assert rig.resident == "Qwen3.5-35B-A3B"
        assert child_ctx.client is parent_client
        ran.append(spec.child_id)
        return subagent.SubagentOutcome(
            role="explore",
            session_id=child_ctx.session_id,
            ok=True,
            digest="35B worker inspected calc.py:1 add_bonus",
            spans=[],
            child_id=spec.child_id,
        )

    t0 = time.monotonic()
    sched = subagent.SubagentScheduler(
        parent_ctx,
        [subagent.SubagentSpec(
            role="explore",
            brief="Inspect calc.py on 35B worker",
            profile="qwen35",
            child_id="w_35b",
        )],
        runner=_worker_35b,
        mgr=mgr,
    )
    res = sched.run()
    elapsed = time.monotonic() - t0

    assert elapsed < 5.0, f"Possible self-wait deadlock ({elapsed:.2f}s)"
    assert ran == ["w_35b"]
    assert res.outcomes[0].ok and "add_bonus" in res.outcomes[0].digest
    assert rig.unload_count == 0
    assert rig.overlaps == []
    parent_ctx.model_lease.release()
    assert mgr.snapshot()["active_leases"] == []


# --------------------------------------------------------------------------- #
# 3. Failure recovery matrix
# --------------------------------------------------------------------------- #


def test_fault_unload_veto_blocks_child_and_reclaims_parent_lease(
    tmp_path, monkeypatch
):
    root, _, _, _ = _init_dirty_repo(tmp_path)
    rig = _SingleGpuRig(initial_model="Qwen3-27B")
    rig.veto_unload = True
    monkeypatch.setattr(
        llm_mod, "unload_model",
        lambda client, **kw: rig.unload(client.model),
    )

    cfg = _make_cfg(root, model="Qwen3-27B")
    mgr = _make_mgr(tmp_path)
    parent_client = _LocalModelClient(rig, "Qwen3-27B", is_parent=True)
    parent_lease = mgr.acquire("ses_veto", LOCAL_URL, "Qwen3-27B", cfg=cfg)
    parent_ctx = session_ctx.SessionContext(
        session_id="ses_veto", root=root, cfg=cfg,
        client=parent_client, model_lease=parent_lease,
    )

    child_called = []
    sched = subagent.SubagentScheduler(
        parent_ctx,
        [subagent.SubagentSpec(role="explore", brief="scan", profile="qwen9", child_id="c1")],
        runner=lambda ctx, s: child_called.append(s.child_id),
        client_factory=lambda child_cfg, s: _LocalModelClient(rig, child_cfg.model),
        mgr=mgr,
    )
    res = sched.run()
    assert child_called == []
    assert not res.outcomes[0].ok
    assert "unload refused" in res.outcomes[0].error.lower() or "vetoed" in res.outcomes[0].error.lower()
    assert rig.resident == "Qwen3-27B"
    assert parent_ctx.model_lease is not None
    parent_ctx.model_lease.release()
    assert mgr.snapshot()["active_leases"] == []


def test_fault_child_oom_cleanly_reloads_parent_zero_leaks(tmp_path, monkeypatch):
    root, _, _, _ = _init_dirty_repo(tmp_path)
    rig = _SingleGpuRig(initial_model="Qwen3-27B")
    monkeypatch.setattr(
        llm_mod, "unload_model",
        lambda client, **kw: rig.unload(client.model),
    )

    cfg = _make_cfg(root, model="Qwen3-27B")
    mgr = _make_mgr(tmp_path)
    parent_client = _LocalModelClient(rig, "Qwen3-27B", is_parent=True)
    parent_lease = mgr.acquire("ses_oom", LOCAL_URL, "Qwen3-27B", cfg=cfg)
    parent_ctx = session_ctx.SessionContext(
        session_id="ses_oom", root=root, cfg=cfg,
        client=parent_client, model_lease=parent_lease,
    )

    def _oom_factory(spec, target):
        raise RuntimeError("CUDA OOM loading Qwen3-9B")

    sched = subagent.SubagentScheduler(
        parent_ctx,
        [subagent.SubagentSpec(role="explore", brief="scan", profile="qwen9", child_id="c1")],
        runner=lambda ctx, s: None,
        client_factory=_oom_factory,
        mgr=mgr,
    )
    res = sched.run()
    assert not res.outcomes[0].ok
    assert "CUDA OOM" in res.outcomes[0].error
    # Parent cleanly reloaded & lease reclaimed!
    assert rig.resident == "Qwen3-27B"
    assert parent_client.warmup_calls == 1
    assert parent_ctx.model_lease is not None
    parent_ctx.model_lease.release()
    assert mgr.snapshot()["active_leases"] == []


def test_fault_parent_reload_failure_preserves_results_and_retries_reload_alone(
    tmp_path, monkeypatch
):
    root, _, _, _ = _init_dirty_repo(tmp_path)
    rig = _SingleGpuRig(initial_model="Qwen3-27B")
    rig.fail_parent_reload_once = True
    _block_external_network(monkeypatch, rig)
    monkeypatch.setattr(
        llm_mod, "unload_model",
        lambda client, **kw: rig.unload(client.model),
    )

    cfg = _make_cfg(root, model="Qwen3-27B", allow_hosted=False, local_only=True)
    mgr = _make_mgr(tmp_path)
    parent_client = _LocalModelClient(rig, "Qwen3-27B", is_parent=True)
    log = events_mod.EventLog(root, enabled=False)
    captured: list[tuple[str, dict]] = []
    log.listeners.append(lambda k, f: captured.append((k, dict(f))))
    bus = events_mod.SessionEventBus("ses_reload_fail", sink=log)

    parent_lease = mgr.acquire("ses_reload_fail", LOCAL_URL, "Qwen3-27B", cfg=cfg)
    parent_ctx = session_ctx.SessionContext(
        session_id="ses_reload_fail", root=root, cfg=cfg,
        client=parent_client, event_bus=bus, model_lease=parent_lease,
    )

    child_runs = [0]

    def _runner(child_ctx, spec):
        child_runs[0] += 1
        return subagent.SubagentOutcome(
            role="explore", session_id=child_ctx.session_id, ok=True,
            digest="PRESERVED CHILD RESULT: found root cause in calc.py:2",
            spans=[], child_id=spec.child_id,
        )

    def _factory(child_cfg, spec):
        c = _LocalModelClient(rig, child_cfg.model)
        c.warmup()
        return c

    sched = subagent.SubagentScheduler(
        parent_ctx,
        [subagent.SubagentSpec(role="explore", brief="find bug", profile="qwen9", child_id="c1")],
        runner=_runner,
        client_factory=_factory,
        mgr=mgr,
    )
    res = sched.run()

    # Child result is PRESERVED despite parent reload failure!
    assert len(res.outcomes) == 1 and res.outcomes[0].ok
    assert "PRESERVED CHILD RESULT" in res.outcomes[0].digest
    assert res.parent_reload_failed is True
    assert "CUDA OOM" in res.parent_reload_error
    # Zero leases leaked & zero cloud fallback!
    assert parent_ctx.model_lease is None
    assert mgr.snapshot()["active_leases"] == []
    assert rig.external_requests == []
    swap_states = [f.get("to_state") for k, f in captured if k == "subagent_swap"]
    assert "FAILED_RELOAD_RECOVERABLE" in swap_states

    # Retry ONLY parent reload — child is NOT re-run!
    assert sched.retry_parent_reload() is True
    assert child_runs[0] == 1
    assert res.parent_reload_failed is False
    assert rig.resident == "Qwen3-27B"
    assert parent_ctx.model_lease is not None
    assert rig.external_requests == []

    parent_ctx.model_lease.release()
    assert mgr.snapshot()["active_leases"] == []


def test_fault_cancel_mid_swap_and_mid_child_zero_leaked_leases_or_worktrees(
    tmp_path, monkeypatch
):
    root, before_bytes, staged_before, status_before = _init_dirty_repo(tmp_path)
    monkeypatch.setattr(
        llm_mod, "unload_model",
        lambda client, **kw: client.rig.unload(client.model),
    )

    # Case A: cancel_event fires mid-swap (during parent unload)
    rig_a = _SingleGpuRig(initial_model="Qwen3-27B")
    cancel_a = threading.Event()
    rig_a.cancel_on_unload = cancel_a
    cfg_a = _make_cfg(root, model="Qwen3-27B")
    mgr_a = _make_mgr(tmp_path / "a")
    lease_a = mgr_a.acquire("ses_cancel_a", LOCAL_URL, "Qwen3-27B", cfg=cfg_a)
    ctx_a = session_ctx.SessionContext(
        session_id="ses_cancel_a", root=root, cfg=cfg_a,
        client=_LocalModelClient(rig_a, "Qwen3-27B", is_parent=True),
        cancel_event=cancel_a, model_lease=lease_a,
    )
    child_ran_a = []
    sched_a = subagent.SubagentScheduler(
        ctx_a,
        [subagent.SubagentSpec(role="general", brief="edit", profile="qwen9", child_id="c1")],
        runner=lambda ctx, s: child_ran_a.append(s.child_id),
        client_factory=lambda child_cfg, s: _LocalModelClient(rig_a, child_cfg.model),
        mgr=mgr_a,
    )
    res_a = sched_a.run()
    assert child_ran_a == []
    assert res_a.outcomes[0].status == "cancelled"
    assert mgr_a.snapshot()["active_leases"] == []

    # Case B: cancel_event fires mid-child inside a general worktree
    rig_b = _SingleGpuRig(initial_model="Qwen3-27B")
    cancel_b = threading.Event()
    cfg_b = _make_cfg(root, model="Qwen3-27B")
    mgr_b = _make_mgr(tmp_path / "b")
    lease_b = mgr_b.acquire("ses_cancel_b", LOCAL_URL, "Qwen3-27B", cfg=cfg_b)
    ctx_b = session_ctx.SessionContext(
        session_id="ses_cancel_b", root=root, cfg=cfg_b,
        client=_LocalModelClient(rig_b, "Qwen3-27B", is_parent=True),
        cancel_event=cancel_b, model_lease=lease_b,
    )
    seen_worktrees: list[Path] = []

    def _cancel_inside_child(child_ctx, spec):
        seen_worktrees.append(Path(child_ctx.root))
        cancel_b.set()
        return subagent.SubagentOutcome(
            role="general", session_id=child_ctx.session_id,
            ok=False, digest="", spans=[], child_id=spec.child_id,
            status="cancelled", error="cancelled mid-child",
        )

    def _factory_b(child_cfg, spec):
        c = _LocalModelClient(rig_b, child_cfg.model)
        c.warmup()
        return c

    sched_b = subagent.SubagentScheduler(
        ctx_b,
        [subagent.SubagentSpec(role="general", brief="edit", profile="qwen9", child_id="c1")],
        runner=_cancel_inside_child,
        client_factory=_factory_b,
        mgr=mgr_b,
    )
    res_b = sched_b.run()
    assert not res_b.outcomes[0].ok
    assert mgr_b.snapshot()["active_leases"] == []
    # Ephemeral worktree MUST be cleaned up (0 leaked worktrees!)
    assert seen_worktrees and not seen_worktrees[0].exists()
    wt_list = subprocess.check_output(["git", "worktree", "list", "--porcelain"], cwd=root, text=True, encoding="utf-8")
    assert wt_list.count("worktree ") == 1
    assert subprocess.check_output(["git", "diff", "--cached"], cwd=root, text=True, encoding="utf-8") == staged_before
    status_after = "\n".join(
        line for line in subprocess.check_output(
            ["git", "status", "--porcelain"], cwd=root, text=True, encoding="utf-8"
        ).splitlines()
        if not line.endswith(".pedacito/") and ".pedacito/" not in line
    )
    assert status_after == status_before.strip()


def test_fault_competing_sibling_tab_waits_without_stealing_gpu_mid_handoff(
    tmp_path, monkeypatch
):
    root, _, _, _ = _init_dirty_repo(tmp_path)
    rig = _SingleGpuRig(initial_model="Qwen3-27B")
    monkeypatch.setattr(
        llm_mod, "unload_model",
        lambda client, **kw: rig.unload(client.model),
    )

    cfg = _make_cfg(root, model="Qwen3-27B")
    mgr = _make_mgr(tmp_path)
    parent_client = _LocalModelClient(rig, "Qwen3-27B", is_parent=True)
    parent_lease = mgr.acquire("tab_parent", LOCAL_URL, "Qwen3-27B", cfg=cfg)
    parent_ctx = session_ctx.SessionContext(
        session_id="tab_parent", root=root, cfg=cfg,
        client=parent_client, model_lease=parent_lease,
    )

    order: list[str] = []
    child_entered = threading.Event()
    sibling_started = threading.Event()
    sibling_err: list[BaseException] = []

    def _sibling_thread():
        child_entered.wait(timeout=5.0)
        sibling_started.set()
        try:
            sib_lease = mgr.acquire(
                "tab_sibling", LOCAL_URL, "Qwen3-14B", cfg=cfg, timeout_s=10.0
            )
            order.append("sibling_acquired")
            sib_lease.release()
        except BaseException as exc:
            sibling_err.append(exc)

    def _child_runner(child_ctx, spec):
        order.append("child_running")
        child_entered.set()
        sibling_started.wait(timeout=5.0)
        # Hold briefly while sibling is queued behind the HandoffTicket
        time.sleep(0.15)
        order.append("child_done")
        return subagent.SubagentOutcome(
            role="explore", session_id=child_ctx.session_id,
            ok=True, digest="ok", spans=[], child_id=spec.child_id,
        )

    def _factory(child_cfg, spec):
        c = _LocalModelClient(rig, child_cfg.model)
        c.warmup()
        return c

    t = threading.Thread(target=_sibling_thread, daemon=True)
    t.start()

    sched = subagent.SubagentScheduler(
        parent_ctx,
        [subagent.SubagentSpec(role="explore", brief="scan", profile="qwen9", child_id="c1")],
        runner=_child_runner,
        client_factory=_factory,
        mgr=mgr,
    )
    res = sched.run()
    assert res.outcomes[0].ok
    order.append("parent_resumed")
    # Sibling MUST still be waiting until parent releases its resumed lease!
    assert "sibling_acquired" not in order
    parent_ctx.model_lease.release()
    t.join(timeout=5.0)

    assert not sibling_err
    assert order == ["child_running", "child_done", "parent_resumed", "sibling_acquired"]
    assert mgr.snapshot()["active_leases"] == []


def test_fault_auto_route_allow_hosted_false_blocks_hosted_delegation_zero_egress(
    tmp_path, monkeypatch
):
    root, _, _, _ = _init_dirty_repo(tmp_path)
    rig = _SingleGpuRig(initial_model="Qwen3-27B")
    _block_external_network(monkeypatch, rig)

    cfg = _make_cfg(root, model="Qwen3-27B", allow_hosted=False, local_only=False)
    idx = Index(root, [])
    mgr = _make_mgr(tmp_path)
    parent_client = _LocalModelClient(rig, "Qwen3-27B", is_parent=True)
    parent_lease = mgr.acquire("ses_no_hosted", LOCAL_URL, "Qwen3-27B", cfg=cfg)
    parent_ctx = session_ctx.SessionContext(
        session_id="ses_no_hosted", root=root, cfg=cfg, idx=idx,
        client=parent_client, model_lease=parent_lease,
    )

    # 1. Via SubagentScheduler
    sched = subagent.SubagentScheduler(
        parent_ctx,
        [subagent.SubagentSpec(
            role="verifier", brief="review externally",
            profile="hosted_cloud", child_id="h1",
        )],
        runner=lambda ctx, s: pytest.fail("hosted runner must never be invoked"),
        mgr=mgr,
    )
    res = sched.run()
    assert not res.outcomes[0].ok
    assert "hosted" in res.outcomes[0].error.lower()
    assert rig.external_requests == []

    # 2. Via tool_task_dispatch
    with session_ctx.use_session(parent_ctx):
        err = exec_tools.tool_task_dispatch(
            idx, cfg, parent_client,
            {"role": "verifier", "profile": "hosted_cloud", "content": "check calc.py"},
        )
    assert err.startswith("ERROR:")
    assert "hosted" in err.lower()
    assert rig.external_requests == []

    parent_ctx.model_lease.release()
    assert mgr.snapshot()["active_leases"] == []


# --------------------------------------------------------------------------- #
# 4. Production integration seams: gui/jobs.py model_lease & subagent_step
# --------------------------------------------------------------------------- #


def test_gui_jobs_binds_session_context_model_lease_in_run_task_and_run_auto():
    src_task = inspect.getsource(gui_jobs.run_task)
    src_auto = inspect.getsource(gui_jobs.run_auto)
    for name, src in (("run_task", src_task), ("run_auto", src_auto)):
        assert "sess.model_lease = lease" in src, f"{name} must bind SessionContext.model_lease"
        assert "active_lease = getattr(sess, \"model_lease\"" in src, (
            f"{name} must release the live (possibly resumed) model_lease in finally"
        )


def test_tools_execution_emits_subagent_step_events(tmp_path):
    root, _, _, _ = _init_dirty_repo(tmp_path)
    cfg = _make_cfg(root, model="Qwen3-27B")
    cfg.execution_mode = "two_phase"
    idx = Index(root, [])

    log = events_mod.EventLog(root, enabled=False)
    captured: list[tuple[str, dict]] = []
    log.listeners.append(lambda kind, fields: captured.append((kind, dict(fields))))
    bus = events_mod.SessionEventBus("ses_step_test", sink=log)

    class _StepDouble:
        def __init__(self) -> None:
            self.cfg = cfg
            self.site = ""
            self.usage = SimpleNamespace(prompt_tokens=200, completion_tokens=30, cost_usd=0.0)
            self._steps = [
                {"action": "read", "file": "calc.py", "start": 1, "end": 2},
                {"action": "done"},
            ]

        def chat_json(self, *a, **kw):
            return self._steps.pop(0) if self._steps else {"action": "done"}

        def chat(self, *a, **kw):
            return "calc.py:1 defines add_bonus."

    client = _StepDouble()
    parent_ctx = session_ctx.SessionContext(
        session_id="ses_step_test", root=root, cfg=cfg, idx=idx,
        client=client, event_bus=bus, mode="interactive",
    )
    with session_ctx.use_session(parent_ctx):
        out = exec_tools.tool_task_dispatch(
            idx, cfg, client,
            {"role": "explore", "content": "Where is add_bonus defined?"},
        )
    assert "add_bonus" in out
    kinds = [k for k, _ in captured]
    assert "subagent_start" in kinds
    assert "subagent_step" in kinds
    assert "subagent_finished" in kinds
    step_events = [f for k, f in captured if k == "subagent_step"]
    assert step_events[0]["step_index"] == 1
    assert step_events[0]["action"]
    assert step_events[0]["parent_session_id"] == "ses_step_test"
