"""WP-9315 P1 (Slice 15B): subagent patch-back fan-in -- bounded briefs,
file ownership, read-only shared evidence, isolated edits, same-file and
cross-file semantic conflict detection, stall-stop that keeps accepted work
and reclaims leaked leases, rejected output, failed verification, and the
parent's independent verification of the combined patch with the root and
child receipts tied under one receipt id.

Covered behaviours
------------------
* the bounded worker brief (``materialize_worker_brief``'s 4000-char bound,
  mirrored by ``clip_brief`` / ``WorkerOwnership``) travels with the
  ownership contract built from a campaign ``WorkPackage``;
* a worker's patch is refused for writes outside its file ownership
  (``target_files``) and for writes to read-only shared evidence, before the
  parent is touched, with the recoverable proposal retained;
* workers edit in isolated staging areas; the parent stays untouched until a
  submission is accepted, and the user's pre-existing dirty edits survive;
* two workers on the SAME file: the first applies, the second surfaces a
  structured ``hash_drift`` conflict (never a clobber) and BOTH proposals are
  retained (W081);
* two workers on DIFFERENT files coupled by an import/call edge: the campaign
  mutex check (``campaign.compute_mutex_locks`` over the project index)
  records the semantic coupling on the receipt;
* stopping a stalled worker keeps every accepted patch, declines its late
  result (W084 stale attempts) and reclaims its model lease (no leak);
* rejected output (sensitive path, out-of-scope) never touches the parent;
* the combined patch is verified INDEPENDENTLY in the parent (hash integrity,
  syntax, test command, injected checker): a semantically broken combination
  fails verification while the accepted work stays in the tree;
* ``finalize`` ties the root verification receipt to every child receipt under
  one deterministic receipt id and persists the combined receipt.
"""
from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import campaign, leases, subagent, subagent_patchback as sp

pytestmark = pytest.mark.skipif(not shutil.which("git"),
                                reason="git is not installed")

HOSTED_A = "https://api-one.example.com/v1"
HOSTED_B = "https://api-two.example.com/v1"


# ---------------------------------------------------------------------------
# fixtures / helpers
# ---------------------------------------------------------------------------

def _git(root: Path, *args: str) -> str:
    p = subprocess.run(["git", *args], cwd=str(root), check=False,
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace")
    return (p.stdout or "") + (p.stderr or "")


def _init_repo(tmp_path: Path) -> Path:
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "a@b.c"], cwd=tmp_path,
                   check=True)
    subprocess.run(["git", "config", "user.name", "test"], cwd=tmp_path,
                   check=True)
    subprocess.run(["git", "config", "core.autocrlf", "false"], cwd=tmp_path,
                   check=True)
    return tmp_path


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write(root: Path, rel: str, text: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8", newline="\n")


def _commit(root: Path, *rels: str) -> None:
    subprocess.run(["git", "add", *rels], cwd=root, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=root, check=True)


def _worker(root: Path, session_id: str, name: str,
            edits: dict[str, str]) -> tuple[Any, sp.ChildDiff]:
    """One isolated staging area with the worker's edits applied; returns the
    staging area and the child-only diff extracted against its base."""
    staging = sp.prepare_staging(root, session_id=session_id, name=name,
                                 dirty_policy="carry_over")
    for rel, text in edits.items():
        _write(staging.path, rel, text)
    diff = sp.extract_child_diff(staging.path, staging.base_content)
    return staging, diff


# ---------------------------------------------------------------------------
# 1. bounded briefs travel with the ownership contract
# ---------------------------------------------------------------------------

def test_bounded_brief_is_clipped_and_travels_with_ownership(tmp_path):
    # The existing bounded-brief check (materialize_worker_brief) keeps a
    # huge delegation prompt within its 4000-char bound...
    cfg = SimpleNamespace(_delegation_plan=None, _task_text="Fix " + "x" * 9000,
                          _task_allowlist=())
    materialized = subagent.materialize_worker_brief(cfg, "general", "")
    assert len(materialized) <= 4000
    assert materialized.endswith("[brief clipped]")

    # ...clip_brief mirrors that bound exactly...
    assert sp.clip_brief("y" * 5000) == "y" * 3980 + "\n...[brief clipped]"
    assert sp.clip_brief("short brief") == "short brief"

    # ...and the ownership contract bounds its own brief at construction.
    own = sp.WorkerOwnership("1", brief="z" * 9000, owned=("a.py",))
    assert len(own.brief) <= 4000
    assert own.brief.endswith("[brief clipped]")

    # A campaign work package's target_files become the worker's file
    # ownership; its handoff brief travels with the contract (bounded).
    wp = campaign.WorkPackage(
        "WP-1", target_files=["src/a.py", "src/b.py"],
        handoff_brief="implement the parser " + "w" * 6000)
    ownership = sp.ownership_from_work_package(wp, child_id="w1",
                                               read_only=("docs/",))
    assert ownership.child_id == "w1"
    assert ownership.owned == ("src/a.py", "src/b.py")
    assert ownership.read_only == ("docs/",)
    assert len(ownership.brief) <= 4000
    assert ownership.brief.endswith("[brief clipped]")


# ---------------------------------------------------------------------------
# 2. file ownership + read-only shared evidence (isolated edits preserved)
# ---------------------------------------------------------------------------

def test_ownership_gate_refuses_unowned_and_read_only_writes(tmp_path):
    root = _init_repo(tmp_path)
    _write(root, "a.py", "a = 1\n")
    _write(root, "b.py", "b = 2\n")
    _write(root, "docs/shared.md", "shared evidence\n")
    _commit(root, "a.py", "b.py", "docs/shared.md")

    own = sp.WorkerOwnership("w1", brief="fix a.py only",
                             owned=("a.py",), read_only=("docs/",))
    coord = sp.PatchBackCoordinator(root)
    coord.register(own)

    staging, diff = _worker(root, "s-w1", "w1", {
        "a.py": "a = 1  # owned edit\n",
        "b.py": "b = 999  # NOT owned\n",
        "docs/shared.md": "tampered evidence\n",   # read-only shared evidence
    })
    try:
        # The isolated edit itself is fine -- the gate refuses it at fan-in.
        assert sorted(diff.touched()) == ["a.py", "b.py", "docs/shared.md"]
        receipt = coord.submit("w1", diff)
        assert not receipt.ok and receipt.action == "conflict"
        kinds = {v.rel: v.kind for v in receipt.ownership_violations}
        assert kinds == {"b.py": "out_of_ownership",
                         "docs/shared.md": "read_only_evidence"}
        # Nothing was written: the parent is untouched.
        assert (root / "a.py").read_text(encoding="utf-8") == "a = 1\n"
        assert (root / "b.py").read_text(encoding="utf-8") == "b = 2\n"
        assert (root / "docs/shared.md").read_text(
            encoding="utf-8") == "shared evidence\n"
        # The refused proposal is retained for recovery (W081).
        assert Path(receipt.proposal_path).exists()
        assert "tampered evidence" in Path(receipt.proposal_path).read_text(
            encoding="utf-8")
    finally:
        sp.cleanup_staging(staging)

    # A worker confined to its ownership applies cleanly.
    staging2, diff2 = _worker(root, "s-w2", "w2", {"a.py": "a = 2\n"})
    try:
        own2 = sp.WorkerOwnership("w2", owned=("a.py",))
        coord.register(own2)
        receipt2 = coord.submit("w2", diff2)
        assert receipt2.ok and receipt2.action == "applied"
        assert (root / "a.py").read_text(encoding="utf-8") == "a = 2\n"
    finally:
        sp.cleanup_staging(staging2)


def test_read_only_evidence_wins_over_ownership(tmp_path):
    root = _init_repo(tmp_path)
    _write(root, "docs/contract.md", "contract v1\n")
    _commit(root, "docs/contract.md")
    own = sp.WorkerOwnership("w1", owned=("docs/contract.md",),
                             read_only=("docs/",))
    coord = sp.PatchBackCoordinator(root)
    coord.register(own)
    staging, diff = _worker(root, "s-ro", "w-ro",
                            {"docs/contract.md": "contract v2\n"})
    try:
        receipt = coord.submit("w1", diff)
        assert not receipt.ok
        assert receipt.ownership_violations[0].kind == "read_only_evidence"
        assert (root / "docs/contract.md").read_text(
            encoding="utf-8") == "contract v1\n"
    finally:
        sp.cleanup_staging(staging)


# ---------------------------------------------------------------------------
# 3. isolated edits: the parent stays untouched until an accepted submission
# ---------------------------------------------------------------------------

def test_isolated_edits_keep_parent_and_user_dirty_state_until_submit(
        tmp_path):
    root = _init_repo(tmp_path)
    _write(root, "clean.txt", "clean base\n")
    _write(root, "user.txt", "user base\n")
    _commit(root, "clean.txt", "user.txt")
    # The user's own uncommitted edit (carried over into every staging base).
    _write(root, "user.txt", "user dirty edit\n")

    user_before = (root / "user.txt").read_bytes()
    stage_a, diff_a = _worker(root, "s-a", "wa", {"clean.txt": "A edit\n"})
    stage_b, diff_b = _worker(root, "s-b", "wb", {"clean.txt": "B edit\n"})
    try:
        coord = sp.PatchBackCoordinator(root)
        # Both workers edit in their OWN isolated staging area; the parent is
        # untouched while they run.
        assert stage_a.path != stage_b.path
        assert (root / "clean.txt").read_text(encoding="utf-8") == "clean base\n"
        assert (root / "user.txt").read_bytes() == user_before

        rec_a = coord.submit("a", diff_a)
        assert rec_a.ok and rec_a.action == "applied"
        assert (root / "clean.txt").read_text(encoding="utf-8") == "A edit\n"
        # The user's pre-existing dirty edit survives the fan-in byte-for-byte.
        assert (root / "user.txt").read_bytes() == user_before

        # Worker B's same-file submission now conflicts (see test 4).
        rec_b = coord.submit("b", diff_b)
        assert not rec_b.ok and rec_b.action == "conflict"
        assert any(c.kind == "hash_drift" and c.rel == "clean.txt"
                   for c in rec_b.conflicts)
        assert (root / "clean.txt").read_text(encoding="utf-8") == "A edit\n"
    finally:
        sp.cleanup_staging(stage_a)
        sp.cleanup_staging(stage_b)


# ---------------------------------------------------------------------------
# 4. same-file conflicts: structured conflict, both proposals retained
# ---------------------------------------------------------------------------

def test_same_file_conflict_keeps_first_worker_and_both_proposals(tmp_path):
    root = _init_repo(tmp_path)
    _write(root, "gen.txt", "base\n")
    _commit(root, "gen.txt")

    stage_a, diff_a = _worker(root, "s-a", "wa",
                              {"gen.txt": "worker A proposal\n"})
    stage_b, diff_b = _worker(root, "s-b", "wb",
                              {"gen.txt": "worker B proposal\n"})
    try:
        # Up-front detection: the fan-in sees the shared file before submitting.
        same = sp.detect_same_file_conflicts({"a": diff_a, "b": diff_b})
        assert len(same) == 1
        assert same[0].rel == "gen.txt"
        assert same[0].children == ("a", "b")

        coord = sp.PatchBackCoordinator(root)
        rec_a = coord.submit("a", diff_a, worktree_branch=stage_a.branch)
        assert rec_a.ok and rec_a.action == "applied"
        rec_b = coord.submit("b", diff_b, worktree_branch=stage_b.branch)
        # Never a clobber: the second worker surfaces a structured conflict.
        assert not rec_b.ok and rec_b.action == "conflict"
        assert any(c.kind == "hash_drift" and c.rel == "gen.txt"
                   for c in rec_b.conflicts)
        # The accepted work is kept.
        assert (root / "gen.txt").read_text(encoding="utf-8") == \
            "worker A proposal\n"
        # BOTH proposals are retained as recoverable .diff artifacts (W081).
        recovery = root / ".pedacito" / "recovery"
        assert (recovery / "a.diff").exists()
        assert (recovery / "b.diff").exists()
        assert "worker B proposal" in (recovery / "b.diff").read_text(
            encoding="utf-8")
    finally:
        sp.cleanup_staging(stage_a)
        sp.cleanup_staging(stage_b)


# ---------------------------------------------------------------------------
# 5. semantic conflicts across DIFFERENT files (campaign mutex check)
# ---------------------------------------------------------------------------

def _semantic_repo(tmp_path: Path) -> Path:
    root = _init_repo(tmp_path)
    _write(root, "api.py", "def helper():\n    return 1\n")
    _write(root, "consumer.py",
           "from api import helper\n\n\ndef use():\n    return helper()\n")
    _commit(root, "api.py", "consumer.py")
    return root


def test_semantic_conflict_across_different_files_is_detected_and_recorded(
        tmp_path):
    root = _semantic_repo(tmp_path)
    index = campaign.load_or_build_index(root)
    assert index is not None

    stage_a, diff_a = _worker(root, "s-a", "wa",
                              {"api.py": "def helper():\n    return 2\n"})
    stage_b, diff_b = _worker(root, "s-b", "wb",
                              {"consumer.py":
                               "from api import helper\n\n\n"
                               "def use():\n    return helper()\n\n\n"
                               "def use2():\n    return helper()\n"})
    try:
        # The campaign mutex check couples the two workers over the import
        # edge even though no file is touched twice.
        sem = sp.detect_semantic_conflicts({"a": diff_a, "b": diff_b},
                                           index=index)
        assert sem, "expected a semantic coupling between api.py and consumer.py"
        assert any({c.rel_a, c.rel_b} == {"api.py", "consumer.py"}
                   for c in sem)
        # No same-file conflict: the files are disjoint.
        assert sp.detect_same_file_conflicts({"a": diff_a, "b": diff_b}) == ()

        coord = sp.PatchBackCoordinator(root, index=index)
        rec_a = coord.submit("a", diff_a)
        assert rec_a.ok and rec_a.action == "applied"
        rec_b = coord.submit("b", diff_b)
        assert rec_b.ok and rec_b.action == "applied"
        # The coupling is RECORDED on the later receipt (never refused on its
        # own -- the parent verification is what catches a broken combination).
        assert rec_b.semantic_conflicts
        assert any("api.py" in c.detail and "consumer.py" in c.detail
                   for c in rec_b.semantic_conflicts)
        assert rec_a.semantic_conflicts == ()
        assert (root / "api.py").read_text(encoding="utf-8") == \
            "def helper():\n    return 2\n"
        assert "def use2():" in (root / "consumer.py").read_text(
            encoding="utf-8")
    finally:
        sp.cleanup_staging(stage_a)
        sp.cleanup_staging(stage_b)


def test_semantic_conflicts_need_no_index(tmp_path):
    root = _semantic_repo(tmp_path)
    _write(root, "api.py", "def helper():\n    return 2\n")
    _write(root, "consumer.py", "from api import helper\n")
    diff_a = sp.ChildDiff((sp.ChildChange(
        "api.py", "modified", "x", "y", b"", b""),))
    diff_b = sp.ChildDiff((sp.ChildChange(
        "consumer.py", "modified", "x", "y", b"", b""),))
    assert sp.detect_semantic_conflicts({"a": diff_a, "b": diff_b}) == ()


# ---------------------------------------------------------------------------
# 6. stop a stalled worker: accepted work kept, late result declined
# ---------------------------------------------------------------------------

def test_stop_keeps_accepted_work_and_declines_late_completion(tmp_path):
    root = _init_repo(tmp_path)
    _write(root, "done.py", "a = 1\n")
    _write(root, "stalled.py", "b = 1\n")
    _commit(root, "done.py", "stalled.py")

    stage_a, diff_a = _worker(root, "s-a", "wa", {"done.py": "a = 2\n"})
    stage_b, diff_b = _worker(root, "s-b", "wb",
                              {"stalled.py": "b = 2  # never lands\n"})
    try:
        coord = sp.PatchBackCoordinator(root)
        rec_a = coord.submit("a", diff_a)
        assert rec_a.ok and rec_a.action == "applied"

        # The stalled worker is stopped BEFORE it completes.
        stop_rec = coord.stop("b", session_id="s-b")
        assert stop_rec.stopped and not stop_rec.ok
        assert coord.is_stopped("b")
        assert coord.stopped_children() == ("b",)

        # The late completion after the Stop is declined (W084): the parent is
        # untouched by it, and the late proposal is still retained.
        late = coord.submit("b", diff_b, attempt_id=1)
        assert late.action == "declined" and not late.ok
        assert "stopped" in late.detail
        assert Path(late.proposal_path).exists()
        # Accepted work is KEPT: stopping never rolls it back.
        assert (root / "done.py").read_text(encoding="utf-8") == "a = 2\n"
        assert (root / "stalled.py").read_text(encoding="utf-8") == "b = 1\n"
    finally:
        sp.cleanup_staging(stage_a)
        sp.cleanup_staging(stage_b)


def test_retry_supersedes_a_stale_attempt(tmp_path):
    root = _init_repo(tmp_path)
    _write(root, "work.py", "x = 1\n")
    _commit(root, "work.py")

    stage, diff = _worker(root, "s-r", "wr", {"work.py": "x = 2\n"})
    try:
        coord = sp.PatchBackCoordinator(root)
        new_attempt = coord.retry("r")          # supersede attempt 1
        assert new_attempt == 2
        stale = coord.submit("r", diff, attempt_id=1)
        assert stale.action == "stale" and not stale.ok
        assert "stale" in stale.detail
        assert (root / "work.py").read_text(encoding="utf-8") == "x = 1\n"
        current = coord.submit("r", diff, attempt_id=2)
        assert current.ok and current.action == "applied"
        assert (root / "work.py").read_text(encoding="utf-8") == "x = 2\n"
    finally:
        sp.cleanup_staging(stage)


# ---------------------------------------------------------------------------
# 7. rejected output never touches the parent
# ---------------------------------------------------------------------------

def test_rejected_output_never_touches_the_parent(tmp_path):
    root = _init_repo(tmp_path)
    _write(root, "in.txt", "in scope\n")
    _write(root, "other.txt", "other\n")
    _write(root, ".env", "SECRET=1\n")
    _commit(root, "in.txt", "other.txt", ".env")

    coord = sp.PatchBackCoordinator(root)
    staging, diff = _worker(root, "s-bad", "wbad", {
        "in.txt": "edited in scope\n",
        "other.txt": "edited out of scope\n",
        ".env": "SECRET=2\n",
    })
    try:
        own = sp.WorkerOwnership("bad", evidence_scope=("in.txt",))
        coord.register(own)
        receipt = coord.submit("bad", diff)
        assert not receipt.ok and receipt.action == "conflict"
        kinds = {c.rel: c.kind for c in receipt.conflicts}
        assert kinds.get("other.txt") == "scope_violation"
        assert kinds.get(".env") in ("sensitive_path", "scope_violation")
        assert "in.txt" not in kinds
        # The parent is completely untouched by the rejected output.
        assert (root / "in.txt").read_text(encoding="utf-8") == "in scope\n"
        assert (root / "other.txt").read_text(encoding="utf-8") == "other\n"
        assert (root / ".env").read_text(encoding="utf-8") == "SECRET=1\n"
        # The rejected proposal is retained for recovery.
        assert Path(receipt.proposal_path).exists()
    finally:
        sp.cleanup_staging(staging)


# ---------------------------------------------------------------------------
# 8. independent parent verification of the combined patch
# ---------------------------------------------------------------------------

def test_verify_parent_patch_checks_integrity_syntax_and_checker(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "good.py").write_text("x = 1\n", encoding="utf-8", newline="\n")
    (root / "bad.py").write_text("def (:\n", encoding="utf-8", newline="\n")
    receipt = sp.verify_parent_patch(
        root, ["good.py", "bad.py", "deleted.py"],
        expected_hashes={"good.py": _sha(b"x = 1\n"),
                         "bad.py": _sha(b"def (:\n"),
                         "deleted.py": ""})          # a verified deletion
    assert not receipt.ok
    by_name = {(c.name, c.rel): c.ok for c in receipt.checks}
    assert by_name[("hash", "good.py")] is True
    assert by_name[("syntax", "bad.py")] is False
    assert by_name[("hash", "deleted.py")] is True     # absent == ""
    assert receipt.receipt_id

    # An injected checker can fail (or raise) the verification.
    def failing(root_, files):
        return [{"name": "custom", "ok": False, "detail": "boom"}]

    receipt2 = sp.verify_parent_patch(root, ["good.py"], checker=failing)
    assert not receipt2.ok
    assert any(c.name == "custom" and not c.ok for c in receipt2.checks)

    def raising(root_, files):
        raise RuntimeError("checker exploded")

    receipt3 = sp.verify_parent_patch(root, ["good.py"], checker=raising)
    assert not receipt3.ok
    assert any(c.name == "checker" and not c.ok for c in receipt3.checks)


def test_failed_verification_keeps_accepted_work_and_marks_receipt(tmp_path):
    root = _semantic_repo(tmp_path)
    test_cmd = f"{sys.executable} -c 'import consumer; consumer.use()'"

    stage_a, diff_a = _worker(root, "s-a", "wa",
                              {"api.py": "def helper_v2():\n    return 2\n"})
    stage_b, diff_b = _worker(root, "s-b", "wb",
                              {"consumer.py":
                               "from api import helper\n\n\n"
                               "def use():\n    return helper()\n\n\n"
                               "def use2():\n    return helper()\n"})
    try:
        coord = sp.PatchBackCoordinator(
            root, index=campaign.load_or_build_index(root),
            test_command=test_cmd)
        rec_a = coord.submit("a", diff_a)
        rec_b = coord.submit("b", diff_b)
        assert rec_a.ok and rec_b.ok

        combined = coord.finalize()
        # The combined patch is semantically broken: the parent's independent
        # verification (test command) fails...
        assert not combined.root_receipt.ok
        assert not combined.ok
        assert any(c.name == "test_command" and not c.ok
                   for c in combined.root_receipt.checks)
        # ...while the accepted work stays in the tree (repairable).
        assert (root / "api.py").read_text(encoding="utf-8") == \
            "def helper_v2():\n    return 2\n"
        assert "def use2():" in (root / "consumer.py").read_text(
            encoding="utf-8")
        assert combined.files == ("api.py", "consumer.py")
    finally:
        sp.cleanup_staging(stage_a)
        sp.cleanup_staging(stage_b)


def test_verification_catches_a_post_apply_clobber(tmp_path):
    root = _init_repo(tmp_path)
    _write(root, "target.py", "base = 1\n")
    _commit(root, "target.py")
    coord = sp.PatchBackCoordinator(root)
    staging, diff = _worker(root, "s-c", "wc", {"target.py": "base = 2\n"})
    try:
        rec = coord.submit("c", diff)
        assert rec.ok and rec.action == "applied"
        assert coord.verify().ok
        # Someone clobbers the applied file AFTER the patch-back...
        _write(root, "target.py", "base = 999  # clobbered\n")
        receipt = coord.verify()
        assert not receipt.ok
        assert any(c.name == "hash" and c.rel == "target.py" and not c.ok
                   for c in receipt.checks)
    finally:
        sp.cleanup_staging(staging)


# ---------------------------------------------------------------------------
# 9. leaked leases: stop reclaims, reconcile reports
# ---------------------------------------------------------------------------

def test_stop_reclaims_the_workers_lease_and_reconcile_reports_leaks(tmp_path):
    root = _init_repo(tmp_path)
    _write(root, "f.txt", "x\n")
    _commit(root, "f.txt")
    mgr = leases.ModelLeaseManager()
    mgr.acquire("s-stalled", HOSTED_A, "m1", timeout_s=5)
    mgr.acquire("s-dead", HOSTED_B, "m2", timeout_s=5)
    held = {l["session_id"] for l in mgr.snapshot()["active_leases"]}
    assert {"s-stalled", "s-dead"} <= held

    coord = sp.PatchBackCoordinator(root, lease_manager=mgr)
    # A stalled worker is stopped: its session lease is reclaimed with it.
    stop_rec = coord.stop("1", session_id="s-stalled")
    assert stop_rec.lease_released
    held = {l["session_id"] for l in mgr.snapshot()["active_leases"]}
    assert "s-stalled" not in held

    # A worker that died without releasing leaks its lease until reconciled.
    report = coord.reconcile_leases(["s-dead"])
    assert report["released"] == 1
    assert report["leaked"] and report["leaked"][0]["session_id"] == "s-dead"
    assert report["residual"] == []
    held = {l["session_id"] for l in mgr.snapshot()["active_leases"]}
    assert "s-dead" not in held

    # No lease manager: stop still works, no crash, nothing released.
    coord2 = sp.PatchBackCoordinator(root)
    rec2 = coord2.stop("9", session_id="s-none")
    assert rec2.action == "declined" and not rec2.lease_released
    # reconcile without a manager is a safe no-op report.
    empty = sp.reconcile_stopped_leases(None, ["x"])
    assert empty["released"] == 0 and empty["leaked"] == []


# ---------------------------------------------------------------------------
# 10. the combined receipt ties root and child receipts together
# ---------------------------------------------------------------------------

def test_combined_receipt_ties_root_and_child_receipts(tmp_path):
    root = _init_repo(tmp_path)
    _write(root, "a.py", "a = 1\n")
    _write(root, "b.py", "b = 1\n")
    _commit(root, "a.py", "b.py")

    stage_a, diff_a = _worker(root, "s-a", "wa", {"a.py": "a = 2\n"})
    stage_b, diff_b = _worker(root, "s-b", "wb", {"b.py": "b = 2\n"})
    try:
        coord = sp.PatchBackCoordinator(root)
        coord.register(sp.WorkerOwnership("a", owned=("a.py",),
                                          brief="fix a.py"))
        coord.register(sp.WorkerOwnership("b", owned=("b.py",),
                                          brief="fix b.py"))
        rec_a = coord.submit("a", diff_a, worktree_branch=stage_a.branch)
        rec_b = coord.submit("b", diff_b, worktree_branch=stage_b.branch)
        assert rec_a.ok and rec_b.ok

        combined = coord.finalize()
        assert combined.ok
        assert len(combined.receipt_id) == 64
        assert combined.files == ("a.py", "b.py")
        # The root verification receipt and every child receipt carry the same
        # combined receipt id -- they are tied together.
        assert combined.root_receipt.ok
        assert combined.root_receipt.combined_receipt_id == combined.receipt_id
        assert all(cr.receipt_id == combined.receipt_id
                   for cr in combined.child_receipts)
        assert {cr.child_id for cr in combined.child_receipts} == {"a", "b"}

        # The combined receipt is persisted and reloads consistent.
        path = Path(combined.persisted_path)
        assert path.exists()
        assert path.name == f"patchback-{combined.receipt_id[:16]}.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        assert data["receipt_id"] == combined.receipt_id
        assert data["root_receipt"]["combined_receipt_id"] == \
            combined.receipt_id
        assert all(cr["receipt_id"] == combined.receipt_id
                   for cr in data["child_receipts"])
        assert data["files"] == ["a.py", "b.py"]

        # Deterministic: a second finalize ties the same id together.
        again = coord.finalize()
        assert again.receipt_id == combined.receipt_id
    finally:
        sp.cleanup_staging(stage_a)
        sp.cleanup_staging(stage_b)


def test_no_op_worker_and_incomplete_fan_in(tmp_path):
    root = _init_repo(tmp_path)
    _write(root, "f.txt", "x\n")
    _commit(root, "f.txt")
    coord = sp.PatchBackCoordinator(root)
    # A worker that produced no changes: a clean no-op, never a conflict.
    empty = sp.ChildDiff(())
    rec = coord.submit("idle", empty)
    assert rec.action == "no-op" and rec.ok
    # A registered-but-unsubmitted child has no receipt; the combined receipt
    # only ties the children that actually reported.
    coord.register(sp.WorkerOwnership("ghost", owned=("f.txt",)))
    combined = coord.finalize()
    assert combined.ok
    assert {cr.child_id for cr in combined.child_receipts} == {"idle"}