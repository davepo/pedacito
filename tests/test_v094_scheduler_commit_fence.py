"""WP03 (v0.9.4 P1): scheduler cancellation fence, verified staged fan-in,
worker bounds and safe orphan recovery.

Covers the R04 findings (F05b cross-file semantic coupling, F05c semantically
malformed patch-back, F06 late completion after cancel) and the WP03 fan-in
contract: no immediate per-child parent writes, combined candidate validation
before parent mutation, independent verification evidence distinct from worker
self-reports, bounded worker progress/tokens/elapsed time, and safe reclaim of
abandoned owned worktrees/leases on the next scheduler startup.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import leases, session_ctx, subagent, worktree  # noqa: E402
from pedacito.config import Config  # noqa: E402

pytestmark = pytest.mark.skipif(not shutil.which("git"),
                                reason="git is not installed")


@pytest.fixture(autouse=True)
def _isolate():
    leases.reset_default_lease_manager()
    subagent._active_schedulers.clear()
    yield
    leases.reset_default_lease_manager()
    subagent._active_schedulers.clear()


def _write(root: Path, rel: str, text: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8", newline="\n")


def _repo(tmp_path: Path, files: dict[str, str], name: str = "proj") -> Path:
    root = tmp_path / name
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    # Parent and worker checkouts must start with byte-identical files.
    subprocess.run(["git", "config", "core.autocrlf", "false"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"],
                   cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=root, check=True)
    for rel, text in files.items():
        _write(root, rel, text)
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=root, check=True)
    return root


def _cfg(**kw):
    cfg = Config()
    cfg.base_url = ""
    cfg.model = ""
    cfg.profiles = {}
    cfg.roles = {}
    cfg.allow_write = True
    cfg.allow_subagents = True
    cfg.permission_mode = "workspace-write"
    cfg.log_events = False
    for key, value in kw.items():
        setattr(cfg, key, value)
    return cfg


def _parent(root: Path, cfg) -> tuple[session_ctx.SessionContext, list]:
    events: list = []
    ctx = session_ctx.SessionContext(
        root=root, cfg=cfg, mode="interactive",
        event_bus=SimpleNamespace(
            emit=lambda kind, **fields: events.append((kind, fields))))
    return ctx, events


def _general(child_id: str, scope: tuple[str, ...]) -> subagent.SubagentSpec:
    return subagent.SubagentSpec("general", f"edit {scope}", scope,
                                 child_id=child_id)


def _finished(events: list) -> list[dict]:
    return [f for k, f in events if k == "subagent_finished"]


def _patchbacks(events: list) -> list[dict]:
    return [f for k, f in events if k == "subagent_patchback"]


def test_cancel_during_general_worker_fences_late_patchback(tmp_path):
    root = _repo(tmp_path, {"late.py": "LATE = 1\n", "README.md": "base\n"})
    _write(root, "README.md", "USER DIRTY README\n")
    dirty = (root / "README.md").read_bytes()
    parent, events = _parent(root, _cfg())
    started, release = threading.Event(), threading.Event()

    def runner(ctx, spec, evidence=None):
        started.set()
        release.wait(timeout=10)
        _write(ctx.root, "late.py", "LATE = 2  # late completion after cancel\n")
        return subagent.SubagentOutcome(
            "general", ctx.session_id, True, "late edit", [],
            verified=True)

    sched = subagent.SubagentScheduler(
        parent, [_general("sub-1", ("late.py",))], runner=runner)
    box: dict = {}

    def run():
        try:
            box["res"] = sched.run()
        except BaseException as exc:
            box["err"] = f"{type(exc).__name__}: {exc}"

    th = threading.Thread(target=run, daemon=True)
    th.start()
    assert started.wait(30)
    sched.cancel_child("sub-1")
    release.set()
    th.join(10)
    assert not th.is_alive() and "err" not in box
    res = box["res"]
    out = res.outcomes[0]
    assert out.status == "cancelled" and not out.ok
    assert (root / "late.py").read_text(encoding="utf-8") == "LATE = 1\n"
    assert (root / "README.md").read_bytes() == dirty
    assert not any(f.get("ok") and f.get("action") == "applied"
                   for f in _patchbacks(events))
    assert not any(f.get("status") == "done" and f.get("ok")
                   for f in _finished(events))
    assert "sub-1" in res.cancelled_children
    assert not subprocess.check_output(
        ["git", "branch", "--list", "pedacito/sub-*"], cwd=root,
        text=True, encoding="utf-8").strip()


def test_scheduler_rejects_cross_file_semantic_coupling_before_parent(tmp_path):
    root = _repo(tmp_path, {
        "api.py": "def helper():\n    return 1\n",
        "consumer.py": ("from api import helper\n\n\n"
                        "def use():\n    return helper()\n"),
    })
    parent, events = _parent(root, _cfg())

    def runner(ctx, spec, evidence=None):
        if spec.child_id == "sub-1":
            _write(ctx.root, "api.py", "def helper_v2():\n    return 2\n")
        else:
            _write(ctx.root, "consumer.py",
                   "from api import helper\n\n\ndef use():\n"
                   "    return helper()\n\n\ndef use2():\n"
                   "    return helper()\n")
        return subagent.SubagentOutcome("general", ctx.session_id, True,
                                        "edited", [])

    outcomes = subagent.run_parallel_subagents(
        parent,
        [_general("sub-1", ("api.py",)),
         _general("sub-2", ("consumer.py",))],
        runner=runner)
    assert not any(o.ok and getattr(o.patch_result, "action", "") == "applied"
                   for o in outcomes)
    assert all(o.patch_result is not None
               and o.patch_result.action == "conflict" for o in outcomes)
    assert (root / "api.py").read_text(encoding="utf-8") == \
        "def helper():\n    return 1\n"
    assert "def use2():" not in (root / "consumer.py").read_text(encoding="utf-8")
    kinds = {c.kind for o in outcomes for c in o.patch_result.conflicts}
    assert "cross_file_coupling" in kinds
    assert any(k == "subagent_conflict" for k, _ in events)
    assert not subprocess.check_output(
        ["git", "branch", "--list", "pedacito/sub-*"], cwd=root,
        text=True, encoding="utf-8").strip()


def test_scheduler_rejects_duplicate_definitions_and_lost_route_handler(
        tmp_path):
    original = (
        'from fastapi import APIRouter\n'
        'router = APIRouter()\n\n'
        '@router.post("/api/git/stage")\n'
        'def stage(payload):\n'
        '    return payload\n\n'
        'def _git_unstage(root, paths):\n'
        '    return paths\n')
    corrupted = (
        'from fastapi import APIRouter\n'
        'router = APIRouter()\n\n'
        'def _git_stage(root, paths):\n'
        '    return paths\n\n'
        'def _git_unstage(root, paths):\n'
        '    return paths\n\n'
        'def _git_unstage(root, paths):\n'
        '    return paths\n')
    root = _repo(tmp_path, {"routes.py": original})
    _write(root, "README.md", "base\n")
    _write(root, "README.md", "USER DIRTY README\n")
    dirty = (root / "README.md").read_bytes()
    parent, _events = _parent(root, _cfg())

    def runner(ctx, spec, evidence=None):
        _write(ctx.root, "routes.py", corrupted)
        return subagent.SubagentOutcome(
            "general", ctx.session_id, True, "edited routes.py", [],
            verified=True)

    outcomes = subagent.run_parallel_subagents(
        parent, [_general("sub-1", ("routes.py",))], runner=runner)
    out = outcomes[0]
    assert not out.ok and out.status == "failed"
    assert out.patch_result is not None and out.patch_result.action == "conflict"
    kinds = {c.kind for c in out.patch_result.conflicts}
    assert "duplicate_definition" in kinds
    assert "lost_route_handler" in kinds
    assert (root / "routes.py").read_text(encoding="utf-8") == original
    assert (root / "README.md").read_bytes() == dirty
    assert (root / ".pedacito" / "recovery" / "sub-1.diff").exists()
    # Verification evidence is distinct from the worker's self-report.
    assert out.verified is False
    assert out.parent_verified is False
    assert out.verification is not None and not out.verification.ok
    assert out.worker_report["claimed_verified"] is True
    assert out.worker_report["source"] == "worker"


def test_staged_fanin_keeps_parent_untouched_until_combined_commit(tmp_path):
    root = _repo(tmp_path, {"a.py": "A = 1\n", "b.py": "B = 1\n"})
    parent, events = _parent(root, _cfg())
    first_written = threading.Event()

    def runner(ctx, spec, evidence=None):
        if spec.child_id == "sub-1":
            _write(ctx.root, "a.py", "A = 2\n")
            first_written.set()
            return subagent.SubagentOutcome(
                "general", ctx.session_id, True, "a", [], verified=True)
        assert first_written.wait(30)
        # Worker 2 runs while worker 1 has finished from its own point of view:
        # staged fan-in means the parent still holds the pre-commit bytes.
        assert (root / "a.py").read_text(encoding="utf-8") == "A = 1\n"
        _write(ctx.root, "b.py", "B = 2\n")
        return subagent.SubagentOutcome(
            "general", ctx.session_id, True, "b", [], verified=True)

    outcomes = subagent.run_parallel_subagents(
        parent,
        [_general("sub-1", ("a.py",)), _general("sub-2", ("b.py",))],
        runner=runner)
    assert all(o.ok and o.patch_result.action == "applied" for o in outcomes)
    assert (root / "a.py").read_text(encoding="utf-8") == "A = 2\n"
    assert (root / "b.py").read_text(encoding="utf-8") == "B = 2\n"
    for out in outcomes:
        assert out.parent_verified is True
        assert out.verification is not None and out.verification.ok
        assert out.worker_report["source"] == "worker"
        assert out.worker_report["claimed_verified"] is True
        assert out.verification.receipt_id
    applied = [f for f in _patchbacks(events) if f.get("action") == "applied"]
    assert len(applied) == 2


def test_cancelled_general_worker_does_not_block_sibling_commit(tmp_path):
    root = _repo(tmp_path, {"one.py": "ONE = 1\n", "two.py": "TWO = 1\n"})
    parent, events = _parent(root, _cfg())
    started, release = threading.Event(), threading.Event()

    def runner(ctx, spec, evidence=None):
        if spec.child_id == "sub-1":
            started.set()
            release.wait(timeout=10)
            _write(ctx.root, "one.py", "ONE = 2\n")
            return subagent.SubagentOutcome(
                "general", ctx.session_id, True, "late", [], verified=True)
        _write(ctx.root, "two.py", "TWO = 2\n")
        return subagent.SubagentOutcome(
            "general", ctx.session_id, True, "sibling", [], verified=True)

    sched = subagent.SubagentScheduler(
        parent,
        [_general("sub-1", ("one.py",)), _general("sub-2", ("two.py",))],
        runner=runner, max_workers=2)
    box: dict = {}
    th = threading.Thread(target=lambda: box.setdefault("res", sched.run()),
                          daemon=True)
    th.start()
    assert started.wait(30)
    sched.cancel_child("sub-1")
    release.set()
    th.join(15)
    res = box["res"]
    by_id = {o.child_id: o for o in res.outcomes}
    assert by_id["sub-1"].status == "cancelled" and not by_id["sub-1"].ok
    assert by_id["sub-2"].ok and by_id["sub-2"].patch_result.action == "applied"
    assert (root / "one.py").read_text(encoding="utf-8") == "ONE = 1\n"
    assert (root / "two.py").read_text(encoding="utf-8") == "TWO = 2\n"
    applied = [f for f in _patchbacks(events) if f.get("ok")]
    assert [f.get("child_id") for f in applied] == ["sub-2"]


def test_fixture_specific_acceptance_failure_rejected_before_parent(tmp_path):
    root = _repo(tmp_path, {
        "app.py": "def value():\n    return 1\n",
        "check_acceptance.py": ("import app\n"
                                "assert app.value() == 1\n"),
    })
    cfg = _cfg(test_command=f"{sys.executable} check_acceptance.py")
    parent, _events = _parent(root, cfg)

    def runner(ctx, spec, evidence=None):
        _write(ctx.root, "app.py", "def value():\n    return 2\n")
        return subagent.SubagentOutcome(
            "general", ctx.session_id, True, "changed value", [],
            verified=True)

    outcomes = subagent.run_parallel_subagents(
        parent, [_general("sub-1", ("app.py",))], runner=runner)
    out = outcomes[0]
    assert not out.ok and out.status == "failed"
    assert out.patch_result is not None and out.patch_result.action == "conflict"
    assert any(c.kind == "acceptance_failure" for c in out.patch_result.conflicts)
    assert (root / "app.py").read_text(encoding="utf-8") == \
        "def value():\n    return 1\n"


def test_fixture_acceptance_is_discovered_without_explicit_command(tmp_path):
    root = _repo(tmp_path, {
        "app.py": "def value():\n    return 1\n",
        "tests/test_acceptance.py": (
            "import app\n\n"
            "def test_value():\n"
            "    assert app.value() == 1\n"),
    })
    parent, _events = _parent(root, _cfg())

    def runner(ctx, spec, evidence=None):
        _write(ctx.root, "app.py", "def value():\n    return 2\n")
        return subagent.SubagentOutcome(
            "general", ctx.session_id, True, "changed value", [])

    out = subagent.run_parallel_subagents(
        parent, [_general("sub-1", ("app.py",))], runner=runner)[0]
    assert not out.ok
    assert out.patch_result.action == "conflict"
    assert any(c.kind == "acceptance_failure"
               for c in out.patch_result.conflicts)
    assert (root / "app.py").read_text(encoding="utf-8") == \
        "def value():\n    return 1\n"


def test_cancel_during_commit_validation_fences_parent_mutation(tmp_path):
    root = _repo(tmp_path, {"a.py": "A = 1\n"})
    parent, events = _parent(root, _cfg())
    checking = threading.Event()
    release = threading.Event()

    def checker(candidate, files):
        checking.set()
        release.wait(timeout=10)
        return True

    def runner(ctx, spec, evidence=None):
        _write(ctx.root, "a.py", "A = 2\n")
        return subagent.SubagentOutcome(
            "general", ctx.session_id, True, "done", [])

    sched = subagent.SubagentScheduler(
        parent, [_general("sub-1", ("a.py",))], runner=runner,
        candidate_checker=checker)
    box: dict = {}
    th = threading.Thread(target=lambda: box.setdefault("res", sched.run()),
                          daemon=True)
    th.start()
    assert checking.wait(30)
    sched.cancel_all()
    release.set()
    th.join(10)
    res = box["res"]
    assert res.outcomes[0].status == "cancelled"
    assert not res.outcomes[0].ok
    assert (root / "a.py").read_text(encoding="utf-8") == "A = 1\n"
    assert not any(f.get("action") == "applied" for f in _patchbacks(events))
    assert not any(f.get("status") == "done" for f in _finished(events))


def test_remove_recorded_worktree_reclaims_only_provably_dead_owner(tmp_path):
    root = _repo(tmp_path, {"a.py": "A = 1\n"})
    dead = worktree.create_session_worktree(
        root, "dead", session_id="ses_dead", ephemeral=False)
    live = worktree.create_session_worktree(
        root, "live", session_id="ses_live", ephemeral=False)
    worktree.record_owner_pid(dead.state_path, pid=999999,
                              session_id="ses_dead")
    try:
        ok, detail = worktree.remove_recorded_worktree(root, live.path)
        assert not ok and "authoritative" in detail and live.path.exists()
        ok, detail = worktree.remove_recorded_worktree(root, dead.path)
        assert ok, detail
        assert not dead.path.exists()
        assert dead.branch not in subprocess.check_output(
            ["git", "branch", "--list"], cwd=root, text=True,
            encoding="utf-8")
    finally:
        worktree.remove_session_worktree(live, force=True, delete_branch=True)


def test_worker_bounds_stop_oversized_and_slow_workers_before_patchback(tmp_path):
    # Token bound
    root_a = _repo(tmp_path, {"a.py": "A = 1\n"}, name="tok")
    parent_a, events_a = _parent(root_a, _cfg())

    def token_runner(ctx, spec, evidence=None):
        _write(ctx.root, "a.py", "A = 2\n")
        return subagent.SubagentOutcome(
            "general", ctx.session_id, True, "done", [],
            tokens_used=500)

    out_a = subagent.run_parallel_subagents(
        parent_a,
        [subagent.SubagentSpec("general", "edit", ("a.py",), child_id="w1",
                               max_tokens=50)],
        runner=token_runner)[0]
    assert not out_a.ok and out_a.status == "failed"
    assert "token" in out_a.error.lower()
    assert (root_a / "a.py").read_text(encoding="utf-8") == "A = 1\n"
    assert not any(f.get("ok") for f in _patchbacks(events_a))

    # Progress/step bound
    root_b = _repo(tmp_path, {"b.py": "B = 1\n"}, name="steps")
    parent_b, events_b = _parent(root_b, _cfg())

    def step_runner(ctx, spec, evidence=None):
        _write(ctx.root, "b.py", "B = 2\n")
        return subagent.SubagentOutcome(
            "general", ctx.session_id, True, "done", [], steps_used=99)

    out_b = subagent.run_parallel_subagents(
        parent_b,
        [subagent.SubagentSpec("general", "edit", ("b.py",), child_id="w1",
                               max_steps=3)],
        runner=step_runner)[0]
    assert not out_b.ok and out_b.status == "failed"
    assert "progress" in out_b.error.lower() or "step" in out_b.error.lower()
    assert (root_b / "b.py").read_text(encoding="utf-8") == "B = 1\n"
    assert not any(f.get("ok") for f in _patchbacks(events_b))

    # Elapsed-time bound.
    # WP-9906 Slice 8B (Py 3.14 flake root cause): the runner used to park on
    # a test-owned release event, so the only proof that the scheduler stopped
    # the worker promptly was the bare wall-clock `elapsed < 3.0` guard -- a
    # scheduling stall on a loaded Py 3.14 CI runner could trip it with no
    # scheduler defect. The runner now parks on the scheduler's OWN
    # cancel_event fence: fence arrival is the synchronization point and the
    # timing semantics are asserted deterministically (fenced after the 0.15s
    # bound, never before it; the run returns without waiting out the
    # runner's own 10s park).
    root_c = _repo(tmp_path, {"c.py": "C = 1\n"}, name="slow")
    parent_c, events_c = _parent(root_c, _cfg())
    fenced = threading.Event()
    fenced_at: list[float] = []

    def slow_runner(ctx, spec, evidence=None):
        _write(ctx.root, "c.py", "C = 2\n")
        cancel_ev = getattr(ctx, "cancel_event", None)
        if cancel_ev is not None:
            cancel_ev.wait(timeout=10)
        fenced_at.append(time.monotonic())
        fenced.set()
        return subagent.SubagentOutcome("general", ctx.session_id, True,
                                        "late", [])

    t0 = time.monotonic()
    out_c = subagent.run_parallel_subagents(
        parent_c,
        [subagent.SubagentSpec("general", "edit", ("c.py",), child_id="w1",
                               max_seconds=0.15)],
        runner=slow_runner)[0]
    elapsed = time.monotonic() - t0
    # Causally guaranteed by the elapsed-bound path (it sets the child's
    # cancel_event before the scheduler returns); the wait only tolerates a
    # lagging worker-thread wake-up on a stalled runner.
    assert fenced.wait(timeout=5), \
        "the elapsed-bound fence never reached the runner"
    assert fenced_at[0] - t0 >= 0.15     # the bound is respected, never early
    # Hang-guard only (the semantics live in the fence assertions above):
    # the run must return far inside the runner's own 10s park.
    assert elapsed < 9.5
    assert not out_c.ok and out_c.status == "failed"
    assert "time" in out_c.error.lower() or "elapsed" in out_c.error.lower()
    assert (root_c / "c.py").read_text(encoding="utf-8") == "C = 1\n"
    assert not any(f.get("ok") for f in _patchbacks(events_c))
    assert not any(f.get("status") == "done" for f in _finished(events_c))


def test_startup_recovery_reclaims_abandoned_owned_resources_only(tmp_path):
    root = _repo(tmp_path, {"keep.py": "K = 1\n"})
    # Abandoned scheduler-owned worktree with a dead owner PID.
    orphan = worktree.create_session_worktree(
        root, "sub-orphan", session_id="ses_orphan", ephemeral=False)
    worktree.record_owner_pid(orphan.state_path, pid=999999,
                              session_id="ses_orphan")
    orphan_branch = orphan.branch
    # Active worktree owned by this live process.
    active = worktree.create_session_worktree(
        root, "sub-active", session_id="ses_active", ephemeral=False)
    # Unrelated manual worktree/directory: no Pedacito ownership marker.
    unrelated = root / ".pedacito" / "worktrees" / "manual"
    unrelated.mkdir(parents=True, exist_ok=True)
    (unrelated / "notes.txt").write_text("do not touch\n", encoding="utf-8")

    mgr = leases.ModelLeaseManager(single_gpu_pool=False)
    orphan_lease = mgr.acquire("ses_orphan", "https://hosted-a.example/v1",
                               "m-orphan", timeout_s=2)
    active_lease = mgr.acquire("ses_active", "https://hosted-b.example/v1",
                               "m-active", timeout_s=2)
    parent_lease = mgr.acquire("ses_parent", "https://hosted-c.example/v1",
                               "m-parent", timeout_s=2)
    cfg = _cfg()
    cfg._root = str(root)
    parent = session_ctx.SessionContext(
        session_id="ses_parent", root=root, cfg=cfg, mode="interactive")
    parent.model_lease = parent_lease
    sched = subagent.SubagentScheduler(parent, [], mgr=mgr)
    sched.run()
    try:
        assert not orphan.path.exists()
        assert orphan_branch not in subprocess.check_output(
            ["git", "branch", "--list"], cwd=root, text=True,
            encoding="utf-8")
        assert active.path.exists()
        assert unrelated.exists() and (unrelated / "notes.txt").exists()
        held = {l["session_id"] for l in mgr.snapshot()["active_leases"]}
        assert "ses_orphan" not in held
        assert {"ses_active", "ses_parent"} <= held
        rec = sched.recovery_report.get("worktrees") or {}
        assert orphan.path.name in rec.get("removed", [])
        assert "ses_orphan" in rec.get("orphaned_sessions", [])
        assert active_lease.session_id == "ses_active"
        assert orphan_lease.session_id == "ses_orphan"
    finally:
        worktree.remove_session_worktree(active, force=True, delete_branch=True)
        orphan_lease.release()
        active_lease.release()
        parent_lease.release()


def test_cross_process_lease_recovery_never_steals_live_owner(tmp_path):
    lease_dir = tmp_path / "leases"
    lease = leases.CrossProcessDeviceLease(lease_dir)
    lease_dir.mkdir(parents=True, exist_ok=True)
    # Stale record: dead PID.
    (lease_dir / "dead.lease").write_text(json.dumps({
        "token": "dead:1:x", "pool_key": "dead", "session_id": "ses_dead",
        "pid": 999999, "started_at": 1.0, "heartbeat_at": 0.0,
    }), encoding="utf-8")
    # Live record: current PID/start time with stale heartbeat must survive.
    live_dir = tmp_path / "live_leases"
    live = leases.CrossProcessDeviceLease(live_dir)
    tok = live.acquire("pool-live", session_id="ses_live",
                       server_url="http://127.0.0.1:11434",
                       model_id="m", timeout_s=2)
    rec_path = next(live_dir.glob("*.lease"))
    rec = json.loads(rec_path.read_text(encoding="utf-8"))
    rec["heartbeat_at"] = 0.0
    rec["heartbeat_mono"] = 0.0
    rec_path.write_text(json.dumps(rec), encoding="utf-8")
    # Also put a live record in the scanned directory.
    live.lease_dir = lease_dir
    shutil.copy2(rec_path, lease_dir / rec_path.name)
    reclaimed = lease.reclaim_stale()
    assert any(r["lease_file"] == "dead.lease" for r in reclaimed)
    assert not any(r["lease_file"] == rec_path.name for r in reclaimed)
    assert json.loads((lease_dir / "dead.lease").read_text(encoding="utf-8")) == {}
    assert json.loads((lease_dir / rec_path.name).read_text(encoding="utf-8"))["token"] == tok
    live.release(tok)
