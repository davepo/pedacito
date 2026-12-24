"""WP-8401: index-backed campaign planner + dual git/non-git isolation runner.

Deterministic, no live LLM or network. Covers index-backed dependency and
mutex inference, cycle detection, the plan-first approval gate, non-git
serialized execution (checkpoint + overlay + reindex + rollback), git worktree
execution (parallel / serialized / commit / preserve-on-failure), dirty-tree
fallback, SessionStore branching, blackboard advisories, and handoff
propagation.
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito.campaign import (
    CampaignApprovalRequiredError,
    CampaignDAGError,
    CampaignError,
    CampaignPlan,
    CampaignPlanner,
    CampaignRunner,
    WorkPackage,
    approve_plan,
    compute_mutex_locks,
    infer_dependencies,
    plan_campaign,
    topological_order,
)
from pedacito.chunker import chunk_source
from pedacito.config import Config
from pedacito.index import Index
from pedacito.session_store import SessionStore

_HAS_GIT = shutil.which("git") is not None
gitmark = pytest.mark.skipif(not _HAS_GIT, reason="git is not installed")


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #

def _proj(tmp_path: Path, name: str = "proj") -> Path:
    root = tmp_path / name
    root.mkdir()
    (root / "mod.py").write_text("VALUE = 1\n", encoding="utf-8")
    return root


def _tree(root: Path) -> dict:
    out: dict = {}
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root).as_posix()
        out[rel] = p.read_bytes() if p.is_file() else None
    return out


def _git_repo(tmp_path: Path, name: str = "repo") -> Path:
    root = tmp_path / name
    root.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.email", "a@b.c"], cwd=root,
                   check=True)
    subprocess.run(["git", "config", "user.name", "test"], cwd=root,
                   check=True)
    # A non-protected branch so worktree campaigns may merge by default.
    subprocess.run(["git", "branch", "-M", "feature"], cwd=root, check=True)
    (root / "mod.py").write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "mod.py"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=root, check=True)
    return root


def _git(root: Path, *args: str) -> str:
    p = subprocess.run(["git", *args], cwd=str(root), check=False,
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace")
    return (p.stdout or "") + (p.stderr or "")


def _make_index(root: Path, sources: dict[str, str]) -> Index:
    """An in-memory Index from source text; import specifiers are read from
    each module's own imports so graph resolution works without disk I/O."""
    chunks: list = []
    imports: dict[str, list[str]] = {}
    for rel, src in sources.items():
        cs = chunk_source(rel, src)
        chunks.extend(cs)
        specifiers: list[str] = []
        for c in cs:
            for imp in c.imports:
                if imp not in specifiers:
                    specifiers.append(imp)
        imports[rel] = specifiers
    return Index(root, chunks, file_imports=imports)


class RecordingBlackboard:
    """A duck-typed blackboard recording advisory/action calls."""

    def __init__(self):
        self.acquired: list[str] = []
        self.released: list[str] = []
        self.holders: list[str] = []
        self.published: list[tuple[str, dict]] = []
        self._locks: dict[tuple, str] = {}

    def acquire_lock(self, scope, rel, sid, **kw):
        self.acquired.append(rel)
        self.holders.append(sid)
        self._locks[(scope, rel)] = sid
        return True, None

    def release_lock(self, scope, rel, sid):
        self.released.append(rel)
        self._locks.pop((scope, rel), None)
        return True

    def publish(self, scope, topic, sid, payload):
        self.published.append((topic, dict(payload)))
        return None


class ContendingBlackboard:
    """A blackboard whose ``mod.py`` lock is already held by another session."""

    def __init__(self):
        self.acquired: list[str] = []
        self.released: list[str] = []

    class _Advisory:
        holder_session_id = "other-session"

    def acquire_lock(self, scope, rel, sid, **kw):
        if rel == "mod.py":
            return False, ContendingBlackboard._Advisory()
        self.acquired.append(rel)
        return True, None

    def release_lock(self, scope, rel, sid):
        self.released.append(rel)
        return True

    def publish(self, scope, topic, sid, payload):
        return None


# --------------------------------------------------------------------------- #
# data models
# --------------------------------------------------------------------------- #

def test_work_package_dict_roundtrip():
    wp = WorkPackage(
        wp_id="wp-1", title="t", target_files=["a.py"],
        dependencies=["wp-0"], mutex_groups=["gui"], status="applied",
        checkpoint_id="cp_1", micro_facts={"k": "v"}, error=None)
    back = WorkPackage.from_dict(wp.to_dict())
    assert back == wp
    assert back.status == "applied" and back.micro_facts == {"k": "v"}


def test_campaign_plan_dict_roundtrip():
    plan = CampaignPlan(
        campaign_id="c1", goal="g", project_root="/x", is_git=True,
        use_worktrees=True, approved=True,
        work_packages=[WorkPackage("a"), WorkPackage("b", dependencies=["a"])],
        mutex_locks={"gui": ["a", "b"]}, max_cost=1.5, max_minutes=10.0,
        created_at="2026-01-01T00:00:00Z", metadata={"who": "me"})
    back = CampaignPlan.from_dict(json_roundtrip(plan))
    assert back.campaign_id == "c1"
    assert back.approved is True
    assert [w.wp_id for w in back.work_packages] == ["a", "b"]
    assert back.work_packages[1].dependencies == ["a"]
    assert back.mutex_locks == {"gui": ["a", "b"]}
    assert back.max_cost == 1.5 and back.max_minutes == 10.0
    assert back.metadata == {"who": "me"}


def json_roundtrip(plan: CampaignPlan) -> dict:
    import json
    return json.loads(json.dumps(plan.to_dict()))


# --------------------------------------------------------------------------- #
# index-backed inference
# --------------------------------------------------------------------------- #

def test_infer_dependencies_from_imports(tmp_path):
    root = _proj(tmp_path)
    idx = _make_index(root, {
        "pkg/a.py": "def helper():\n    return 1\n",
        "pkg/b.py": "from pkg.a import helper\n\ndef run():\n    return helper()\n",
    })
    wps = [
        WorkPackage("A", target_files=["pkg/a.py"]),
        WorkPackage("B", target_files=["pkg/b.py"]),
    ]
    infer_dependencies(wps, idx)
    assert "A" in wps[1].dependencies          # b.py imports a.py


def test_mutex_overlapping_files(tmp_path):
    root = _proj(tmp_path)
    idx = Index(root, [])
    wps = [
        WorkPackage("A", target_files=["shared.py", "a.py"]),
        WorkPackage("B", target_files=["shared.py", "b.py"]),
        WorkPackage("C", target_files=["c.py"]),
    ]
    locks, groups = compute_mutex_locks(wps, idx)
    # A and B share shared.py -> one group; C independent.
    assert locks
    assert set(groups["A"]) == set(groups["B"])
    assert groups["C"] == []
    for name, members in locks.items():
        assert sorted(members) == sorted(["A", "B"])


def test_mutex_gui_serialization(tmp_path):
    root = _proj(tmp_path)
    idx = Index(root, [])
    wps = [
        WorkPackage("G1", target_files=["pedacito/gui/app.js"]),
        WorkPackage("G2", target_files=["src/style.css"]),
        WorkPackage("B", target_files=["src/backend.py"]),
    ]
    locks, groups = compute_mutex_locks(wps, idx)
    assert "gui" in locks
    assert sorted(locks["gui"]) == ["G1", "G2"]
    assert "gui" in groups["G1"] and "gui" in groups["G2"]
    assert groups["B"] == []


def test_mutex_symbol_impact_overlap(tmp_path):
    root = _proj(tmp_path)
    idx = _make_index(root, {
        "lib.py": "def core():\n    return 1\n",
        "app.py": "from lib import core\n\ndef main():\n    return core()\n",
    })
    wps = [
        WorkPackage("A", target_files=["lib.py"]),
        WorkPackage("B", target_files=["app.py"]),
    ]
    locks, groups = compute_mutex_locks(wps, idx)
    # app.py imports lib.py: A's impact overlaps B's target file.
    assert groups["A"] == groups["B"] == ["mutex-1"]
    assert locks["mutex-1"] == ["A", "B"]


def test_cycle_detection_raises():
    wps = [
        WorkPackage("A", dependencies=["B"]),
        WorkPackage("B", dependencies=["A"]),
    ]
    with pytest.raises(CampaignDAGError) as err:
        topological_order(wps)
    assert "cycle" in str(err.value)


def test_unknown_dependency_raises():
    with pytest.raises(CampaignDAGError) as err:
        topological_order([WorkPackage("A", dependencies=["nope"])])
    assert "unknown" in str(err.value)


def test_duplicate_id_raises():
    with pytest.raises(CampaignDAGError):
        topological_order([WorkPackage("A"), WorkPackage("A")])


def test_planner_assigns_defaults_and_approved_false(tmp_path):
    root = _proj(tmp_path)
    idx = _make_index(root, {"mod.py": "VALUE = 1\n"})
    plan = plan_campaign(
        "do it", [WorkPackage("A", target_files=["mod.py"])],
        project_root=root, index=idx, is_git=False)
    assert plan.approved is False
    assert plan.is_git is False
    # WP-8522 / BUG-005: no test files exist on disk, so the auto-default test
    # command is empty (never a spurious pytest guess that could fail the WP).
    assert plan.work_packages[0].test_command == ""
    assert plan.work_packages[0].profile_tier == "worker_fast"


def test_planner_raises_on_cycle(tmp_path):
    root = _proj(tmp_path)
    with pytest.raises(CampaignDAGError):
        plan_campaign(
            "x",
            [WorkPackage("A", dependencies=["B"]),
             WorkPackage("B", dependencies=["A"])],
            project_root=root, is_git=False)


def test_campaign_planner_class(tmp_path):
    root = _proj(tmp_path)
    planner = CampaignPlanner(index=Index(root, []))
    plan = planner.plan("g", [WorkPackage("A")], project_root=root,
                        is_git=False)
    assert isinstance(plan, CampaignPlan) and plan.approved is False


# --------------------------------------------------------------------------- #
# plan-first approval gate
# --------------------------------------------------------------------------- #

def test_unapproved_plan_refuses_and_mutates_nothing(tmp_path):
    root = _proj(tmp_path)
    before = _tree(root)
    plan = plan_campaign("g", [WorkPackage("A", target_files=["mod.py"])],
                         project_root=root, is_git=False)
    runner = CampaignRunner(plan)
    with pytest.raises(CampaignApprovalRequiredError):
        runner.run()
    with pytest.raises(CampaignApprovalRequiredError):
        runner.execute_wp(plan.work_packages[0])
    # Zero files touched: no .pedacito, no session db, no checkpoint.
    assert _tree(root) == before
    assert not (root / ".pedacito").exists()


def test_approve_plan_unlocks(tmp_path):
    plan = CampaignPlan(campaign_id="c", goal="g", project_root="/tmp")
    assert plan.approved is False
    out = approve_plan(plan)
    assert out is plan and plan.approved is True


# --------------------------------------------------------------------------- #
# non-git serialized execution
# --------------------------------------------------------------------------- #

def test_non_git_success_creates_checkpoint_and_edits(tmp_path):
    root = _proj(tmp_path)
    plan = plan_campaign("g", [WorkPackage("A", target_files=["mod.py"])],
                         project_root=root, is_git=False)
    approve_plan(plan)

    def executor(wp, ctx):
        ctx.ws.edit("mod.py", "VALUE = 1", "VALUE = 2")
        return {"ok": True, "summary": "bumped"}

    runner = CampaignRunner(plan, cfg=Config(), wp_executor=executor)
    result = runner.run()
    assert result["ok"] is True and result["applied"] == ["A"]
    wp = plan.work_packages[0]
    assert wp.status == "applied"
    assert wp.checkpoint_id
    assert wp.ratchet_id == "1"
    assert "VALUE = 2" in (root / "mod.py").read_text(encoding="utf-8")


def test_non_git_failure_rolls_back_to_checkpoint(tmp_path):
    root = _proj(tmp_path)
    before = (root / "mod.py").read_text(encoding="utf-8")
    plan = plan_campaign("g", [WorkPackage("A", target_files=["mod.py"])],
                         project_root=root, is_git=False)
    approve_plan(plan)

    def executor(wp, ctx):
        ctx.ws.edit("mod.py", "VALUE = 1", "VALUE = 999")
        ctx.ws.write("created_by_failure.py", "X = 1\n")
        raise RuntimeError("boom")

    runner = CampaignRunner(plan, cfg=Config(), wp_executor=executor)
    result = runner.run()
    assert result["ok"] is False and result["failed"] == ["A"]
    wp = plan.work_packages[0]
    assert wp.status == "failed"
    assert wp.repair_attempts == 1 and wp.escalated is False
    assert wp.error and "boom" in wp.error
    # Full rollback to the pre-WP checkpoint.
    assert (root / "mod.py").read_text(encoding="utf-8") == before
    assert not (root / "created_by_failure.py").exists()


def test_repair_attempts_escalate(tmp_path):
    root = _proj(tmp_path)
    plan = plan_campaign("g", [WorkPackage("A", target_files=["mod.py"])],
                         project_root=root, is_git=False)
    approve_plan(plan)

    def executor(wp, ctx):
        raise RuntimeError("always fails")

    runner = CampaignRunner(plan, cfg=Config(), wp_executor=executor,
                            max_repair_attempts=0)
    runner.run()
    assert plan.work_packages[0].escalated is True


def test_incremental_reindex_after_apply(tmp_path):
    root = _proj(tmp_path)
    idx = Index(root, [])
    plan = plan_campaign("g", [WorkPackage("A", target_files=["mod.py"])],
                         project_root=root, index=idx, is_git=False)
    approve_plan(plan)

    def executor(wp, ctx):
        ctx.ws.write("new_mod.py", "def fresh():\n    return 42\n")
        return {"ok": True}

    runner = CampaignRunner(plan, cfg=Config(), index=idx,
                            wp_executor=executor)
    runner.run()
    assert "new_mod.py" in idx.files


def test_dependencies_run_in_order_and_block_on_failure(tmp_path):
    root = _proj(tmp_path)
    plan = plan_campaign(
        "g",
        [WorkPackage("A", target_files=["a.txt"]),
         WorkPackage("B", target_files=["b.txt"], dependencies=["A"])],
        project_root=root, is_git=False)
    approve_plan(plan)
    order: list[str] = []

    def executor(wp, ctx):
        order.append(wp.wp_id)
        if wp.wp_id == "A":
            raise RuntimeError("A fails")
        ctx.ws.write(wp.target_files[0], "x\n")
        return {"ok": True}

    runner = CampaignRunner(plan, cfg=Config(), wp_executor=executor)
    result = runner.run()
    assert result["failed"] == ["A"]
    assert result["blocked"] == ["B"]
    assert order == ["A"]
    assert plan.work_packages[1].status == "blocked"


def test_lock_contention_blocks_wp(tmp_path):
    root = _proj(tmp_path)
    bb = ContendingBlackboard()
    plan = plan_campaign("g", [WorkPackage("A", target_files=["mod.py"])],
                         project_root=root, is_git=False)
    approve_plan(plan)

    def executor(wp, ctx):
        ctx.ws.write("never.txt", "x\n")
        return {"ok": True}

    runner = CampaignRunner(plan, cfg=Config(), blackboard=bb,
                            wp_executor=executor)
    result = runner.run()
    assert result["ok"] is False
    wp = plan.work_packages[0]
    assert wp.status == "blocked"
    assert "contention" in (wp.error or "")
    assert not (root / "never.txt").exists()      # executor never ran
    assert not bb.acquired                         # nothing was taken


# --------------------------------------------------------------------------- #
# SessionStore, blackboard, handoffs
# --------------------------------------------------------------------------- #

def test_session_branch_blackboard_and_handoffs(tmp_path):
    root = _proj(tmp_path)
    store = SessionStore(root)
    bb = RecordingBlackboard()
    plan = plan_campaign(
        "chain",
        [WorkPackage("A", target_files=["mod.py"]),
         WorkPackage("B", target_files=["other.py"], dependencies=["A"])],
        project_root=root, is_git=False)
    approve_plan(plan)
    captured: dict = {}

    def executor(wp, ctx):
        if wp.wp_id == "A":
            ctx.ws.write("a_out.txt", "from A\n")
            wp.micro_facts["note"] = "hello"
            return {"ok": True, "summary": "A brief"}
        captured["handoffs"] = [h.to_dict() for h in ctx.handoffs]
        captured["session_ref"] = ctx.session_branch_id
        ctx.ws.write("b_out.txt", "from B\n")
        return {"ok": True, "summary": "B brief"}

    runner = CampaignRunner(plan, cfg=Config(), session_store=store,
                            blackboard=bb, wp_executor=executor)
    result = runner.run()
    assert result["ok"] is True

    # SessionStore branching.
    a, b = plan.work_packages
    assert a.session_branch_id == "wp-A" and b.session_branch_id == "wp-B"
    branches = [br.branch_name for br in store.list_branches(
        _campaign_session_id(store))]
    assert "wp-A" in branches and "wp-B" in branches

    # Blackboard advisories were posted then released, with per-WP holders.
    assert set(bb.acquired) == {"mod.py", "other.py"}
    assert set(bb.released) == {"mod.py", "other.py"}
    assert any(h.endswith(":A") for h in bb.holders)
    assert any(h.endswith(":B") for h in bb.holders)
    assert not bb._locks
    assert any(topic == "campaign_wp" for topic, _ in bb.published)

    # Handoff propagation (EoCC brief + micro_facts + @session ref).
    (handoff,) = captured["handoffs"]
    assert handoff["wp_id"] == "A"
    assert handoff["brief"] == "A brief"
    assert handoff["micro_facts"] == {"note": "hello"}
    assert handoff["session_refs"] and \
        handoff["session_refs"][0].startswith("@session:")


def _campaign_session_id(store: SessionStore) -> str:
    for rec in store.list_sessions(limit=50):
        if rec.title.startswith("campaign:"):
            return rec.session_id
    raise AssertionError("no campaign session found")


# --------------------------------------------------------------------------- #
# git worktree execution
# --------------------------------------------------------------------------- #

@gitmark
def test_git_parallel_non_conflicting_worktrees(tmp_path):
    root = _git_repo(tmp_path)
    plan = plan_campaign(
        "g",
        [WorkPackage("A", target_files=["a.txt"]),
         WorkPackage("B", target_files=["b.txt"])],
        project_root=root, is_git=True, use_worktrees=True)
    approve_plan(plan)
    state = {"active": 0, "max": 0}
    lock = threading.Lock()
    both_running = threading.Barrier(2, timeout=10)

    def executor(wp, ctx):
        with lock:
            state["active"] += 1
            state["max"] = max(state["max"], state["active"])
        try:
            both_running.wait()
            ctx.ws.write(wp.target_files[0], f"content {wp.wp_id}\n")
            return {"ok": True, "summary": wp.wp_id}
        finally:
            with lock:
                state["active"] -= 1

    runner = CampaignRunner(plan, cfg=Config(), wp_executor=executor,
                            max_parallel=2)
    result = runner.run()
    assert result["ok"] is True and result["applied"] == ["A", "B"]
    assert state["max"] == 2                       # genuinely parallel
    a, b = plan.work_packages
    assert a.worktree_branch and b.worktree_branch
    assert a.worktree_branch != b.worktree_branch
    assert a.worktree_path is None and b.worktree_path is None  # cleaned up
    # Both changes landed in the main repo.
    assert (root / "a.txt").read_text(encoding="utf-8") == "content A\n"
    assert (root / "b.txt").read_text(encoding="utf-8") == "content B\n"


@gitmark
def test_git_conflicting_serialized(tmp_path):
    root = _git_repo(tmp_path)
    plan = plan_campaign(
        "g",
        [WorkPackage("A", target_files=["shared.txt"]),
         WorkPackage("B", target_files=["shared.txt"])],
        project_root=root, is_git=True, use_worktrees=True)
    approve_plan(plan)
    assert plan.mutex_locks                       # overlapping files -> a lock
    state = {"active": 0, "max": 0}
    lock = threading.Lock()

    def executor(wp, ctx):
        with lock:
            state["active"] += 1
            state["max"] = max(state["max"], state["active"])
        try:
            time.sleep(0.1)
            ctx.ws.write("shared.txt", f"content {wp.wp_id}\n")
            return {"ok": True, "summary": wp.wp_id}
        finally:
            with lock:
                state["active"] -= 1

    runner = CampaignRunner(plan, cfg=Config(), wp_executor=executor,
                            max_parallel=2)
    result = runner.run()
    assert result["ok"] is True
    assert state["max"] == 1                       # serialized by mutex lock
    assert (root / "shared.txt").exists()


@gitmark
def test_git_failure_preserves_worktree(tmp_path):
    root = _git_repo(tmp_path)
    before = _git(root, "rev-parse", "HEAD")
    plan = plan_campaign("g", [WorkPackage("A", target_files=["a.txt"])],
                         project_root=root, is_git=True, use_worktrees=True)
    approve_plan(plan)

    def executor(wp, ctx):
        ctx.ws.write("a.txt", "partial\n")
        raise RuntimeError("boom")

    runner = CampaignRunner(plan, cfg=Config(), wp_executor=executor)
    result = runner.run()
    assert result["failed"] == ["A"]
    wp = plan.work_packages[0]
    assert wp.status == "failed"
    assert wp.worktree_path and wp.worktree_branch
    assert Path(wp.worktree_path).exists()          # preserved for inspection
    assert (Path(wp.worktree_path) / "a.txt").read_text(
        encoding="utf-8") == "partial\n"
    # The main repo is untouched.
    assert _git(root, "rev-parse", "HEAD") == before
    assert not (root / "a.txt").exists()


@gitmark
def test_git_commit_on_apply(tmp_path):
    root = _git_repo(tmp_path)
    plan = plan_campaign("g", [WorkPackage("A", target_files=["a.txt"])],
                         project_root=root, is_git=True, use_worktrees=True)
    approve_plan(plan)

    def executor(wp, ctx):
        ctx.ws.write("a.txt", "committed\n")
        return {"ok": True, "summary": "A"}

    runner = CampaignRunner(plan, cfg=Config(), wp_executor=executor)
    result = runner.run()
    assert result["ok"] is True
    assert "campaign" in _git(root, "log", "--oneline", "-n", "3")
    assert (root / "a.txt").read_text(encoding="utf-8") == "committed\n"


@gitmark
def test_dirty_git_falls_back_to_serial(tmp_path):
    root = _git_repo(tmp_path)
    (root / "mod.py").write_text("VALUE = 9\n", encoding="utf-8")  # dirty
    plan = plan_campaign("g", [WorkPackage("A", target_files=["a.txt"])],
                         project_root=root, is_git=True, use_worktrees=True)
    approve_plan(plan)

    def executor(wp, ctx):
        ctx.ws.write("a.txt", "serial\n")
        return {"ok": True, "summary": "A"}

    runner = CampaignRunner(plan, cfg=Config(), wp_executor=executor,
                            max_parallel=2)
    result = runner.run()
    assert result["ok"] is True
    wp = plan.work_packages[0]
    # No worktree was used (dirty tree -> serialized native checkpoint/overlay).
    assert wp.worktree_path is None and wp.worktree_branch is None
    assert wp.checkpoint_id                       # native checkpoint still taken
    assert (root / "a.txt").read_text(encoding="utf-8") == "serial\n"


@gitmark
def test_git_use_worktrees_false_serializes(tmp_path):
    root = _git_repo(tmp_path)
    plan = plan_campaign("g", [WorkPackage("A", target_files=["a.txt"])],
                         project_root=root, is_git=True, use_worktrees=False)
    approve_plan(plan)

    def executor(wp, ctx):
        ctx.ws.write("a.txt", "serial\n")
        return {"ok": True}

    runner = CampaignRunner(plan, cfg=Config(), wp_executor=executor)
    runner.run()
    wp = plan.work_packages[0]
    assert wp.worktree_branch is None and wp.worktree_path is None
    assert (root / "a.txt").read_text(encoding="utf-8") == "serial\n"


@gitmark
def test_refuses_merge_into_protected_main(tmp_path):
    root = _git_repo(tmp_path)
    _git(root, "branch", "-M", "main")            # now on a protected branch
    assert _git(root, "symbolic-ref", "--short", "HEAD").strip() == "main"
    plan = plan_campaign("g", [WorkPackage("A", target_files=["a.txt"])],
                         project_root=root, is_git=True, use_worktrees=True)
    approve_plan(plan)
    before = _git(root, "rev-parse", "HEAD").strip()

    def executor(wp, ctx):
        ctx.ws.write("a.txt", "content\n")
        return {"ok": True}

    runner = CampaignRunner(plan, cfg=Config(), wp_executor=executor)
    with pytest.raises(CampaignError) as err:
        runner.run()
    assert "protected branch" in str(err.value)
    # `main` is untouched: no merge commit, no new file, no stray worktree.
    assert _git(root, "rev-parse", "HEAD").strip() == before
    assert not (root / "a.txt").exists()
    assert not (root / ".pedacito" / "worktrees").exists() or \
        not any((root / ".pedacito" / "worktrees").iterdir())


@gitmark
def test_protected_branches_is_configurable(tmp_path):
    root = _git_repo(tmp_path)
    _git(root, "branch", "-M", "master")         # a default-protected name
    assert _git(root, "symbolic-ref", "--short", "HEAD").strip() == "master"
    plan = plan_campaign("g", [WorkPackage("A", target_files=["a.txt"])],
                         project_root=root, is_git=True, use_worktrees=True)
    approve_plan(plan)

    def executor(wp, ctx):
        ctx.ws.write("a.txt", "content\n")
        return {"ok": True}

    # Replacing the protected set (not containing "master") allows the merge.
    runner = CampaignRunner(plan, cfg=Config(), wp_executor=executor,
                            protected_branches=("release",))
    result = runner.run()
    assert result["ok"] is True
    assert (root / "a.txt").read_text(encoding="utf-8") == "content\n"


# --------------------------------------------------------------------------- #
# CAMPAIGN-02: language-aware default_test_command
# --------------------------------------------------------------------------- #

def test_default_test_command_is_language_aware(tmp_path):
    from pedacito.campaign import default_test_command

    js = tmp_path / "js"
    js.mkdir()
    (js / "package.json").write_text(
        '{"scripts": {"test": "vitest run"}}', encoding="utf-8")
    (js / "src").mkdir()
    (js / "src" / "app.test.js").write_text("assert(1)\n", encoding="utf-8")
    # A JS/TS project with a package.json test script AND test files -> npm test.
    assert default_test_command(["src/app.js"], project_root=js) == "npm test"
    # JS targets with no package.json test script -> node --test (test files
    # present on disk).
    bare = tmp_path / "bare"
    bare.mkdir()
    (bare / "a.test.ts").write_text("assert(1)\n", encoding="utf-8")
    assert default_test_command(["a.ts", "b.jsx"], project_root=bare) == \
        "node --test"
    # Rust / Go markers win outright.
    assert default_test_command(["lib.rs"]) == "cargo test"
    assert default_test_command(["main.go"]) == "go test ./..."
    # A package.json test script marks a JS/TS project even with .py targets.
    assert default_test_command(["mod.py"], project_root=js) == "npm test"
    # Otherwise Python keeps the targeted pytest command when a test file
    # exists on disk.
    py = tmp_path / "py"
    py.mkdir()
    (py / "tests").mkdir()
    (py / "tests" / "test_mod.py").write_text(
        "def test_x():\n    assert True\n", encoding="utf-8")
    assert default_test_command(["mod.py"], project_root=py) == \
        "python -m pytest tests/test_mod.py -x -q"
    # WP-8522 / BUG-005: with zero test files on disk, the auto-default is
    # empty (never a spurious `npm test` / pytest that could fail the WP).
    empty = tmp_path / "empty"
    empty.mkdir()
    (empty / "package.json").write_text(
        '{"scripts": {"test": "vitest run"}}', encoding="utf-8")
    assert default_test_command(["src/app.js"], project_root=empty) == ""
    assert default_test_command(["mod.py"], project_root=empty) == ""


# --------------------------------------------------------------------------- #
# CAMPAIGN-03: no silent no-op, real executor wiring
# --------------------------------------------------------------------------- #

def test_runner_refuses_silent_noop_executor(tmp_path):
    root = _proj(tmp_path)
    plan = plan_campaign("g", [WorkPackage("A", target_files=["mod.py"])],
                         project_root=root, is_git=False)
    approve_plan(plan)

    def executor(wp, ctx):
        return {"ok": True, "summary": "nothing to do"}

    runner = CampaignRunner(plan, cfg=Config(), wp_executor=executor)
    result = runner.run()
    assert result["failed"] == ["A"]
    wp = plan.work_packages[0]
    assert wp.status == "failed"
    assert "no file changes" in (wp.error or "")


def test_runner_accepts_explicit_no_change_needed(tmp_path):
    root = _proj(tmp_path)
    plan = plan_campaign("g", [WorkPackage("A", target_files=["mod.py"])],
                         project_root=root, is_git=False)
    approve_plan(plan)

    def executor(wp, ctx):
        return {"ok": True, "summary": "already settled",
                "no_change_needed": True}

    runner = CampaignRunner(plan, cfg=Config(), wp_executor=executor)
    result = runner.run()
    assert result["ok"] is True and result["applied"] == ["A"]
    assert plan.work_packages[0].status == "applied"


def test_default_executor_refuses_silent_noop(tmp_path):
    root = _proj(tmp_path)
    plan = plan_campaign("g", [WorkPackage("A", target_files=["mod.py"])],
                         project_root=root, is_git=False)
    approve_plan(plan)
    runner = CampaignRunner(plan, cfg=Config())          # no wp_executor
    result = runner.run()
    assert result["failed"] == ["A"]
    wp = plan.work_packages[0]
    assert wp.status == "failed"
    assert "no wp_executor" in (wp.error or "")


def test_build_agent_wp_executor_returns_a_callable():
    from pedacito.campaign import WPExecutionContext, build_agent_wp_executor
    executor = build_agent_wp_executor(Config())
    assert callable(executor)
    wp = WorkPackage("A", title="t", target_files=["mod.py"])
    ctx = WPExecutionContext(wp=wp, root=Path("."), ws=None)
    # A hosted worker with auto_route_allow_hosted off must be refused before
    # any index/agent/client is built.
    cfg = Config()
    cfg.auto_route_allow_hosted = False
    cfg.profiles = {"worker_hosted": {"base_url": "https://api.openai.com/v1",
                                      "model": "gpt-4o"}}
    cfg.roles = {"worker": "worker_hosted"}
    cfg.active_profile = "worker_hosted"
    out = build_agent_wp_executor(cfg)(wp, ctx)
    assert out["ok"] is False
    assert "auto_route_allow_hosted" in out["error"]
    assert out["changed_files"] == []


def test_build_agent_wp_executor_ok_none_with_changes_is_success(
        tmp_path, monkeypatch):
    """CAMPAIGN-03: a normal ``TaskResult`` leaves ``ok=None``; real changed
    files must still count as success (no false rollback)."""
    from pedacito.campaign import WPExecutionContext, build_agent_wp_executor
    from pedacito.loop import types as loop_types

    wp = WorkPackage("A", title="edit greeting", target_files=["greeting.js"])
    ctx = WPExecutionContext(wp=wp, root=tmp_path, ws=None, index=object())
    tr = loop_types.TaskResult(results=[], reply="edited greeting",
                               applied=True, changed=["greeting.js"],
                               idx=None,
                               stats={"prompt_tokens": 11,
                                      "completion_tokens": 7,
                                      "cached_tokens": 3, "cost": 0.0})
    assert tr.ok is None

    monkeypatch.setattr("pedacito.loop.orchestrator.run_task",
                        lambda *a, **k: tr)
    monkeypatch.setattr("pedacito.llm.LLMClient", lambda cfg: object())
    monkeypatch.setattr("pedacito.agent.Agent",
                        lambda idx, client, cfg: object())

    out = build_agent_wp_executor(Config())(wp, ctx)
    assert out["ok"] is True
    assert out["changed_files"] == ["greeting.js"]
    assert out["tokens_in"] == 11
    assert out["tokens_out"] == 7
    assert out["cached_tokens"] == 3


# --------------------------------------------------------------------------- #
# CLI-11: explicit test commands run deterministically with captured evidence
# --------------------------------------------------------------------------- #

def test_runner_runs_explicit_test_command_and_captures_output(tmp_path):
    root = _proj(tmp_path)
    plan = plan_campaign(
        "g",
        [WorkPackage("A", target_files=["mod.py"],
                     test_command="python -c \"print('OK-TESTS')\"")],
        project_root=root, is_git=False)
    approve_plan(plan)

    def executor(wp, ctx):
        ctx.ws.edit("mod.py", "VALUE = 1", "VALUE = 2")
        return {"ok": True, "summary": "bumped"}

    runner = CampaignRunner(plan, cfg=Config(), wp_executor=executor,
                            run_test_commands=True)
    result = runner.run()
    assert result["ok"] is True and result["applied"] == ["A"]
    wp = plan.work_packages[0]
    assert wp.status == "applied"
    assert "OK-TESTS" in (wp.micro_facts or {}).get("_test_output", "")


def test_runner_fails_and_rolls_back_on_nonzero_test_command(tmp_path):
    root = _proj(tmp_path)
    before = (root / "mod.py").read_text(encoding="utf-8")
    plan = plan_campaign(
        "g",
        [WorkPackage("A", target_files=["mod.py"],
                     test_command="python -c \"import sys; sys.exit(3)\"")],
        project_root=root, is_git=False)
    approve_plan(plan)

    def executor(wp, ctx):
        ctx.ws.edit("mod.py", "VALUE = 1", "VALUE = 999")
        return {"ok": True, "summary": "bumped"}

    runner = CampaignRunner(plan, cfg=Config(), wp_executor=executor,
                            run_test_commands=True)
    result = runner.run()
    assert result["failed"] == ["A"]
    wp = plan.work_packages[0]
    assert wp.status == "failed"
    assert "test command" in (wp.error or "")
    # The failing package is rolled back to the pre-WP checkpoint.
    assert (root / "mod.py").read_text(encoding="utf-8") == before


def test_runner_skips_auto_default_test_command(tmp_path):
    root = _proj(tmp_path)
    plan = plan_campaign("g", [WorkPackage("A", target_files=["mod.py"])],
                         project_root=root, is_git=False)
    approve_plan(plan)
    # The auto-defaulted pytest command does not exist in this temp project, so
    # it must NOT run even with run_test_commands on (only author-declared
    # commands are executed deterministically).
    def executor(wp, ctx):
        ctx.ws.edit("mod.py", "VALUE = 1", "VALUE = 2")
        return {"ok": True, "summary": "bumped"}

    runner = CampaignRunner(plan, cfg=Config(), wp_executor=executor,
                            run_test_commands=True)
    result = runner.run()
    assert result["ok"] is True and result["applied"] == ["A"]
    assert "_test_output" not in (plan.work_packages[0].micro_facts or {})


def test_build_agent_wp_executor_enables_wp_test_command(tmp_path, monkeypatch):
    """CLI-11: the real executor clones the cfg with ``verify_tests`` on and
    the WP's declared ``test_command`` set, so the loop runs it with consent."""
    from pedacito.campaign import WPExecutionContext, build_agent_wp_executor
    from pedacito.loop import types as loop_types

    captured: dict = {}

    def fake_run_task(root, cfg, client, agent, idx, task, apply=True):
        captured["cfg"] = cfg
        return loop_types.TaskResult(results=[], reply="", applied=True,
                                     changed=["mod.py"], idx=None, stats={})

    monkeypatch.setattr("pedacito.loop.orchestrator.run_task", fake_run_task)
    monkeypatch.setattr("pedacito.llm.LLMClient", lambda cfg: object())
    monkeypatch.setattr("pedacito.agent.Agent",
                        lambda idx, client, cfg: object())

    wp = WorkPackage("A", title="t", target_files=["mod.py"],
                     test_command="npm test")
    ctx = WPExecutionContext(wp=wp, root=tmp_path, ws=None, index=object())
    out = build_agent_wp_executor(Config())(wp, ctx)
    assert out["ok"] is True
    assert captured["cfg"].verify_tests is True
    assert captured["cfg"].test_command == "npm test"


# --------------------------------------------------------------------------- #
# CLI-12: deterministic cycle-breaking for index-inferred dependencies
# --------------------------------------------------------------------------- #

def test_plan_breaks_index_inferred_cycles_deterministically(tmp_path):
    root = _proj(tmp_path)
    # Two functions that call each other across files infer a mutual dependency
    # between the two packages; the planner must break it deterministically.
    idx = _make_index(root, {
        "a.py": "def helper_a():\n    return helper_b()\n",
        "b.py": "def helper_b():\n    return helper_a()\n",
    })
    wps = [
        WorkPackage("H1", target_files=["a.py"]),
        WorkPackage("H2", target_files=["b.py"]),
    ]
    plan = plan_campaign("break the cycle", wps, project_root=root,
                         index=idx, is_git=False)
    order = topological_order(plan.work_packages)
    assert order == ["H1", "H2"]
    by_id = {wp.wp_id: wp for wp in plan.work_packages}
    assert by_id["H1"].dependencies == []
    assert by_id["H2"].dependencies == ["H1"]
    assert plan.metadata.get("dag_warnings")
    # The overlapping/cyclic packages are still serialised via a mutex lock.
    assert plan.mutex_locks


def test_plan_still_raises_on_explicit_cycle_with_index(tmp_path):
    root = _proj(tmp_path)
    idx = Index(root, [])
    with pytest.raises(CampaignDAGError):
        plan_campaign(
            "x",
            [WorkPackage("A", dependencies=["B"]),
             WorkPackage("B", dependencies=["A"])],
            project_root=root, index=idx, is_git=False)


# --------------------------------------------------------------------------- #
# CLI-09: failed WPs / gates route through the RepairEscalationController
# --------------------------------------------------------------------------- #

def test_runner_routes_failed_wp_through_repair_controller(tmp_path):
    from pedacito.campaign_gates import RepairEscalationController
    root = _proj(tmp_path)
    plan = plan_campaign("g", [WorkPackage("A", target_files=["mod.py"])],
                         project_root=root, is_git=False)
    approve_plan(plan)

    calls = {"n": 0}

    def executor(wp, ctx):
        calls["n"] += 1
        if calls["n"] == 1:
            ctx.ws.write("mod.py", "VALUE = 9\n")
            raise RuntimeError("frontend contract failure")
        ctx.ws.write("mod.py", "VALUE = 2\n")
        return {"ok": True, "summary": "fixed", "changed_files": ["mod.py"]}

    controller = RepairEscalationController(root, max_repair_attempts=2)
    runner = CampaignRunner(plan, cfg=Config(), wp_executor=executor,
                            repair_controller=controller)
    result = runner.run()

    assert result["ok"] is True and result["applied"] == ["A"]
    wp = plan.work_packages[0]
    assert wp.status == "applied"
    assert wp.repair_attempts == 1
    assert "VALUE = 2" in (root / "mod.py").read_text(encoding="utf-8")


def test_runner_routes_needs_repair_gate_through_repair(tmp_path):
    from pedacito.campaign_gates import (RepairEscalationController,
                                         TieredGateEvaluator, make_gate_hook)
    root = _proj(tmp_path)
    plan = plan_campaign("g", [WorkPackage("A", target_files=["mod.py"])],
                         project_root=root, is_git=False)
    approve_plan(plan)

    calls = {"n": 0, "gate": 0}

    def executor(wp, ctx):
        calls["n"] += 1
        ctx.ws.write("mod.py", f"VALUE = {calls['n']}\n")
        return {"ok": True, "summary": "edit", "changed_files": ["mod.py"]}

    def gate_caller(messages, max_tokens, schema, tools):
        calls["gate"] += 1
        verdict = "needs_repair" if calls["gate"] == 1 else "approved"
        return '{"verdict": "%s", "required_fixes": ["improve"]}' % verdict

    hook = make_gate_hook(TieredGateEvaluator(llm_caller=gate_caller))
    controller = RepairEscalationController(root, max_repair_attempts=2)
    runner = CampaignRunner(plan, cfg=Config(), wp_executor=executor,
                            gate_hook=hook, repair_controller=controller)
    result = runner.run()

    assert result["ok"] is True and result["applied"] == ["A"]
    wp = plan.work_packages[0]
    assert wp.status == "applied"
    assert wp.repair_attempts == 1
    assert calls["gate"] == 2        # needs_repair, then re-gated approved
    assert calls["n"] == 2           # executor re-ran during repair


def test_runner_without_repair_controller_keeps_legacy_rollback(tmp_path):
    root = _proj(tmp_path)
    before = (root / "mod.py").read_text(encoding="utf-8")
    plan = plan_campaign("g", [WorkPackage("A", target_files=["mod.py"])],
                         project_root=root, is_git=False)
    approve_plan(plan)

    def executor(wp, ctx):
        ctx.ws.write("mod.py", "VALUE = 999\n")
        raise RuntimeError("boom")

    runner = CampaignRunner(plan, cfg=Config(), wp_executor=executor)
    result = runner.run()
    assert result["failed"] == ["A"]
    wp = plan.work_packages[0]
    assert wp.status == "failed" and wp.repair_attempts == 1
    assert (root / "mod.py").read_text(encoding="utf-8") == before


@gitmark
def test_runner_routes_failed_worktree_wp_through_repair(tmp_path):
    from pedacito.campaign_gates import RepairEscalationController
    root = _git_repo(tmp_path)
    plan = plan_campaign("g", [WorkPackage("A", target_files=["a.txt"])],
                         project_root=root, is_git=True, use_worktrees=True)
    approve_plan(plan)

    calls = {"n": 0}

    def executor(wp, ctx):
        calls["n"] += 1
        if calls["n"] == 1:
            ctx.ws.write("a.txt", "bad\n")
            raise RuntimeError("frontend contract failure")
        ctx.ws.write("a.txt", "good\n")
        return {"ok": True, "summary": "fixed", "changed_files": ["a.txt"]}

    controller = RepairEscalationController(root, max_repair_attempts=2)
    runner = CampaignRunner(plan, cfg=Config(), wp_executor=executor,
                            repair_controller=controller)
    result = runner.run()

    assert result["ok"] is True and result["applied"] == ["A"]
    assert (root / "a.txt").read_text(encoding="utf-8") == "good\n"
    assert plan.work_packages[0].repair_attempts == 1


# --------------------------------------------------------------------------- #
# CLI-12: explicit profile_tier is preserved
# --------------------------------------------------------------------------- #

def test_plan_preserves_explicit_profile_tier_from_spec(tmp_path):
    root = _proj(tmp_path)
    plan = plan_campaign(
        "g",
        [{"wp_id": "A", "target_files": ["gui/panel.jsx"],
          "profile_tier": "worker_fast"}],
        project_root=root, is_git=False)
    assert plan.work_packages[0].profile_tier == "worker_fast"

    # The same GUI target without an explicit tier defaults to worker_ui.
    plan2 = plan_campaign(
        "g",
        [{"wp_id": "B", "target_files": ["gui/panel.jsx"]}],
        project_root=root, is_git=False)
    assert plan2.work_packages[0].profile_tier == "worker_ui"


# --------------------------------------------------------------------------- #
# CAM-06: plan-time protected-branch warning
# --------------------------------------------------------------------------- #

@gitmark
def test_plan_records_protected_branch_warning(tmp_path):
    root = _git_repo(tmp_path)
    _git(root, "branch", "-M", "main")
    plan = plan_campaign("g", [WorkPackage("A", target_files=["a.txt"])],
                         project_root=root, is_git=True)
    assert "branch_warning" in plan.metadata
    assert "main" in plan.metadata["branch_warning"]
    assert "git checkout -b" in plan.metadata["branch_warning"]


# --------------------------------------------------------------------------- #
# CAM-07: executor targets the worktree path, not plan.project_root
# --------------------------------------------------------------------------- #

def test_build_agent_wp_executor_reroots_index_and_task_to_worktree(
        tmp_path, monkeypatch):
    from pedacito import index as index_mod
    from pedacito.campaign import WPExecutionContext, build_agent_wp_executor
    from pedacito.loop import types as loop_types

    wt = tmp_path / "worktree"
    wt.mkdir()
    seen = {}

    class FakeIndex:
        def __init__(self, root, chunks):
            seen["built"] = root

        @staticmethod
        def load(root):
            seen["load"] = root
            return None

    monkeypatch.setattr(index_mod, "Index", FakeIndex)

    def fake_run_task(root, cfg, client, agent, idx, task, apply=True):
        seen["task_root"] = root
        return loop_types.TaskResult(results=[], reply="", applied=True,
                                     changed=["a.txt"], idx=None, stats={})

    monkeypatch.setattr("pedacito.loop.orchestrator.run_task", fake_run_task)
    monkeypatch.setattr("pedacito.llm.LLMClient", lambda cfg: object())
    monkeypatch.setattr("pedacito.agent.Agent",
                        lambda idx, client, cfg: object())

    wp = WorkPackage("A", title="t", target_files=["a.txt"])
    ctx = WPExecutionContext(wp=wp, root=tmp_path, ws=None, index=None,
                             worktree_path=str(wt))
    out = build_agent_wp_executor(Config())(wp, ctx)
    assert out["ok"] is True
    assert seen["load"] == wt          # index re-rooted onto the worktree
    assert seen["built"] == wt
    assert seen["task_root"] == wt     # the task ran inside the worktree


def test_build_agent_wp_executor_reroots_a_provided_index_to_worktree(
        tmp_path, monkeypatch):
    """The campaign passes its project-root Index; worktree mode must clone
    and re-root it onto the checkout so tools never write into the root."""
    from pedacito.campaign import WPExecutionContext, build_agent_wp_executor
    from pedacito.index import Index
    from pedacito.loop import types as loop_types

    wt = tmp_path / "worktree"
    wt.mkdir()
    seen = {}

    def fake_run_task(root, cfg, client, agent, idx, task, apply=True):
        seen["task_root"] = root
        seen["index_root"] = idx.root
        return loop_types.TaskResult(results=[], reply="", applied=True,
                                     changed=["a.txt"], idx=None, stats={})

    monkeypatch.setattr("pedacito.loop.orchestrator.run_task", fake_run_task)
    monkeypatch.setattr("pedacito.llm.LLMClient", lambda cfg: object())
    monkeypatch.setattr("pedacito.agent.Agent",
                        lambda idx, client, cfg: object())

    wp = WorkPackage("A", title="t", target_files=["a.txt"])
    ctx = WPExecutionContext(wp=wp, root=tmp_path, ws=None,
                             index=Index(tmp_path, []),
                             worktree_path=str(wt))
    out = build_agent_wp_executor(Config())(wp, ctx)
    assert out["ok"] is True
    assert seen["task_root"] == wt
    assert Path(seen["index_root"]) == wt


# --------------------------------------------------------------------------- #
# R08 P3 campaign semantics regression: markdown mutex, run conflict, rescue
# --------------------------------------------------------------------------- #

def test_r08_p3_markdown_mutex_concurrent_run_409_and_rescue_prerequisite(
        tmp_path, monkeypatch, capsys):
    import json
    from pedacito.campaign import parse_spec
    from pedacito.cli import dispatch

    # 1) Markdown `mutex:`/`mutexes:` directives parse like JSON specs.
    goal, spec_wps = parse_spec(
        "# Mutex campaign\n\n"
        "## WP-1: one\nmutex: shared-gpu\nfiles: one.py\n\n"
        "## WP-2: two\nmutexes: shared-gpu\nfiles: two.py\ndeps: WP-1\n")
    assert goal == "Mutex campaign"
    assert [w["mutex_groups"] for w in spec_wps] == [
        ["shared-gpu"], ["shared-gpu"]]
    assert "mutex:" not in spec_wps[0]["description"]
    plan = plan_campaign(goal, spec_wps, project_root=tmp_path,
                         is_git=False)
    by_id = {wp.wp_id: wp for wp in plan.work_packages}
    assert by_id["WP-1"].mutex_groups == ["shared-gpu"]
    assert by_id["WP-2"].mutex_groups == ["shared-gpu"]
    assert "shared-gpu" in plan.mutex_locks

    # 2) A concurrent `campaign run` is refused with an actionable 409.
    import pedacito.campaign as campaign_mod

    started = threading.Event()
    release = threading.Event()

    def fake_factory(cfg, *, index=None, enforcer=None):
        def executor(wp, ctx):
            started.set()
            assert release.wait(10)
            ctx.ws.write("generated.txt", f"{wp.wp_id} applied\n")
            return {"ok": True, "summary": "ok",
                    "changed_files": ["generated.txt"]}
        return executor

    monkeypatch.setattr(campaign_mod, "build_agent_wp_executor",
                        fake_factory)
    root = tmp_path / "runproj"
    root.mkdir()
    spec = root / "spec.json"
    spec.write_text(json.dumps({
        "goal": "concurrent run",
        "work_packages": [{"wp_id": "WP-1", "title": "one",
                           "target_files": ["generated.txt"]}],
    }), encoding="utf-8")
    assert dispatch.main(["campaign", "plan", "--spec", spec.as_posix(),
                          "--root", root.as_posix(), "--json"]) == 0
    campaign_id = json.loads(capsys.readouterr().out)["campaign_id"]
    assert dispatch.main(["campaign", "approve", campaign_id,
                          "--root", root.as_posix(), "--json"]) == 0
    capsys.readouterr()

    first_result = {}

    def run_first():
        first_result["rc"] = dispatch.main(
            ["campaign", "run", campaign_id, "--root", str(root)])

    t1 = threading.Thread(target=run_first)
    t1.start()
    assert started.wait(10)
    code2 = dispatch.main(["campaign", "run", campaign_id,
                           "--root", str(root), "--json"])
    second = capsys.readouterr()
    assert code2 == 2
    assert "409" in second.out and "conflict" in second.out.lower()
    assert "already active" in second.out
    assert "campaign_run_conflict" in second.out
    release.set()
    t1.join(15)
    assert not t1.is_alive()
    assert first_result.get("rc") in (0, 3)  # single execution, not overlap
    capsys.readouterr()

    # 3) `rescue local-retry` without a model returns an actionable prerequisite.
    cfg = tmp_path / "rescue.toml"
    cfg.write_text(
        'hybrid_consent = true\n'
        'hybrid_rescue_policy = "balanced"\n'
        'hybrid_rescue_allowed_providers = ["provider-a"]\n'
        'hybrid_rescue_allowed_endpoints = ["http://127.0.0.1:9"]\n'
        'hybrid_rescue_allowed_categories = ["file_content", "logs", "history"]\n'
        'hybrid_rescue_max_cost_usd = 0.05\n', encoding="utf-8")
    rescue_spec = tmp_path / "rescue.json"
    rescue_spec.write_text(json.dumps({"preview_id": "missing-preview"}),
                           encoding="utf-8")
    code3 = dispatch.main([
        "campaign", "rescue", "local-retry", "--spec", str(rescue_spec),
        "--root", str(tmp_path), "--config", str(cfg), "--json"])
    refused = capsys.readouterr()
    assert code3 == 2
    payload = json.loads(refused.out)
    assert payload["ok"] is False
    detail = payload["detail"]
    assert "local_model_required" in detail
    assert "prerequisite" in detail.lower()
    assert "--model" in detail and "--spec" in detail
    # CLI flags exist to make the prerequisite reachable.
    parsed = dispatch.build_parser().parse_args([
        "campaign", "rescue", "local-retry", "--model", "local-14b",
        "--run-local"])
    assert parsed.model == "local-14b" and parsed.run_local is True
