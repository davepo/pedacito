"""WP-9109 (Task 9F): dirty-baseline capture, `carry_over` patch-back,
unborn/non-Git isolated staging, policy-checked patch-back, conflict artifacts
(W081) and byte-accurate rollback -- all against real Git repositories.

Covered behaviours
------------------
* a dirty repo (staged + unstaged edits to the SAME file, an untracked file, a
  rename and a deletion) is captured with exact SHA-256 hashes and carried into
  the isolated child worktree, and the child's diff is extracted ONLY against
  that carried-over base -- the user's edits are never lost or restaged;
* an unborn `git init` (no first commit) and a non-Git directory fall back to an
  isolated staging copy with 0 auto-commits;
* out-of-scope and `.env` secret paths are rejected before the parent is touched;
* two workers editing the same file surface a structured conflict and retain
  BOTH proposals (W081);
* ephemeral worktrees are cleaned up in `finally:`.
"""
from __future__ import annotations

import hashlib
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import subagent_patchback as sp
from pedacito import worktree

pytestmark = pytest.mark.skipif(not shutil.which("git"),
                                reason="git is not installed")


# ---------------------------------------------------------------------------
# fixtures / helpers
# ---------------------------------------------------------------------------

def _git(root: Path, *args: str) -> str:
    p = subprocess.run(["git", *args], cwd=str(root), check=False,
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace")
    return (p.stdout or "") + (p.stderr or "")


def _git_out(root: Path, *args: str) -> str:
    p = subprocess.run(["git", *args], cwd=str(root), check=False,
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace")
    return p.stdout or ""


def _git_rc(root: Path, *args: str) -> int:
    p = subprocess.run(["git", *args], cwd=str(root), check=False,
                       capture_output=True)
    return p.returncode


def _init_repo(tmp_path: Path, commit: bool = True) -> Path:
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "a@b.c"], cwd=tmp_path,
                   check=True)
    subprocess.run(["git", "config", "user.name", "test"], cwd=tmp_path,
                   check=True)
    subprocess.run(["git", "config", "core.autocrlf", "false"], cwd=tmp_path,
                   check=True)
    if commit:
        (tmp_path / "seed.txt").write_text("seed\n", encoding="utf-8",
                                           newline="\n")
        subprocess.run(["git", "add", "seed.txt"], cwd=tmp_path, check=True)
        subprocess.run(["git", "commit", "-qm", "init"], cwd=tmp_path,
                       check=True)
    return tmp_path


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _dirty(root: Path) -> list[str]:
    return sorted(worktree.dirty_files(root))


def _staged_diff(root: Path) -> str:
    return _git_out(root, "diff", "--cached", "--binary")


def _make_dirty_repo(root: Path) -> dict[str, bytes]:
    """A dirty repo with staged + unstaged edits to the SAME file, an untracked
    file, a staged rename and a staged deletion. Returns the exact working-tree
    bytes of each dirty path for later byte-for-byte comparison."""
    # a.txt: staged edit, then a further unstaged edit on top (same file).
    (root / "a.txt").write_text("line1\nline2\n", encoding="utf-8",
                                newline="\n")
    (root / "b.txt").write_text("old-name\n", encoding="utf-8", newline="\n")
    (root / "gone.txt").write_text("to delete\n", encoding="utf-8",
                                   newline="\n")
    (root / "clean.txt").write_text("clean base\n", encoding="utf-8",
                                    newline="\n")
    subprocess.run(["git", "add", "a.txt", "b.txt", "gone.txt", "clean.txt"],
                   cwd=root, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=root, check=True)

    (root / "a.txt").write_text("line1\nSTAGED\nline2\n", encoding="utf-8",
                                newline="\n")
    subprocess.run(["git", "add", "a.txt"], cwd=root, check=True)     # staged
    (root / "a.txt").write_text("line1\nSTAGED\nUNSTAGED\nline2\n",
                                encoding="utf-8", newline="\n")       # unstaged
    (root / "new.txt").write_text("untracked\n", encoding="utf-8",
                                  newline="\n")                       # untracked
    subprocess.run(["git", "mv", "b.txt", "c.txt"], cwd=root, check=True)
    subprocess.run(["git", "rm", "-q", "gone.txt"], cwd=root, check=True)

    return {
        "a.txt": (root / "a.txt").read_bytes(),
        "c.txt": (root / "c.txt").read_bytes(),
        "new.txt": (root / "new.txt").read_bytes(),
        "clean.txt": (root / "clean.txt").read_bytes(),
    }


# ---------------------------------------------------------------------------
# 1. dirty-baseline capture (exact hashes)
# ---------------------------------------------------------------------------

def test_capture_dirty_baseline_exact_hashes(tmp_path):
    root = _init_repo(tmp_path)
    before = _make_dirty_repo(root)

    b = sp.capture_dirty_baseline(root)
    assert b.is_git and b.has_head
    # Staged and unstaged edits to the SAME file are captured distinctly: the
    # working bytes hold the final (staged+unstaged) content, the staged bytes
    # hold only the staged content.
    assert b.working_bytes["a.txt"] == before["a.txt"]
    assert b.working["a.txt"] == _sha(before["a.txt"])
    assert b.staged_bytes["a.txt"] == b"line1\nSTAGED\nline2\n"
    assert b.staged["a.txt"] == _sha(b"line1\nSTAGED\nline2\n")
    assert b.working["a.txt"] != b.staged["a.txt"]
    # Untracked file captured with its exact hash.
    assert b.working_bytes["new.txt"] == before["new.txt"]
    assert "new.txt" in b.untracked
    # Rename: the old path is gone (None) and the new path carries the content.
    assert b.working_bytes["b.txt"] is None
    assert b.working_bytes["c.txt"] == before["c.txt"]
    assert b.staged_bytes["b.txt"] is None          # removed from the index
    # Deletion captured as absent.
    assert b.working_bytes["gone.txt"] is None
    # A clean file is NOT in the dirty baseline.
    assert "clean.txt" not in b.working_bytes
    # Capturing must never mutate the repo.
    assert _dirty(root) == ["a.txt", "c.txt", "gone.txt", "new.txt"]


# ---------------------------------------------------------------------------
# 2. carry_over + child-only diff + patch-back + byte-accurate Undo
# ---------------------------------------------------------------------------

def test_carry_over_child_only_diff_and_byte_accurate_undo(tmp_path):
    root = _init_repo(tmp_path)
    before = _make_dirty_repo(root)
    dirty_before = _dirty(root)
    staged_before = _staged_diff(root)

    staging = sp.prepare_staging(root, session_id="ses_1", name="wt",
                                 dirty_policy="carry_over")
    try:
        assert staging.kind == "worktree"
        # The carried-over base includes the user's dirty edits, the rename
        # target and the untracked file -- but not the rename source / deleted.
        base = staging.base_content
        assert base["a.txt"] == before["a.txt"]
        assert base["c.txt"] == before["c.txt"]
        assert base["new.txt"] == before["new.txt"]
        assert "b.txt" not in base and "gone.txt" not in base

        # The child edits a CLEAN file and adds a new one, leaving the user's
        # dirty files alone.
        (staging.path / "clean.txt").write_text("clean edited\n", encoding="utf-8")
        (staging.path / "child.txt").write_text("child new\n", encoding="utf-8")

        diff = sp.extract_child_diff(staging.path, base)
        touched = sorted(c.rel for c in diff.changes)
        # ONLY the child's own changes -- never the carried-over dirty edits.
        assert touched == ["child.txt", "clean.txt"]

        result = sp.patch_back(root, staging.baseline, diff, child_id="sub-1")
        assert result.ok and result.action == "applied"
        assert result.applied == ("child.txt", "clean.txt")

        # The child's changes landed...
        assert (root / "clean.txt").read_text(encoding="utf-8") == "clean edited\n"
        assert (root / "child.txt").read_text(encoding="utf-8") == "child new\n"
        # ...and every user edit is preserved byte-for-byte.
        assert (root / "a.txt").read_bytes() == before["a.txt"]
        assert (root / "c.txt").read_bytes() == before["c.txt"]
        assert (root / "new.txt").read_bytes() == before["new.txt"]
        assert not (root / "b.txt").exists()
        assert not (root / "gone.txt").exists()

        # Byte-accurate Undo: rollback restores the starting working state.
        rb = sp.rollback(root, diff)
        assert rb.ok and set(rb.restored) == {"child.txt", "clean.txt"}
        assert (root / "clean.txt").read_text(encoding="utf-8") == "clean base\n"
        assert not (root / "child.txt").exists()
        assert (root / "a.txt").read_bytes() == before["a.txt"]

        # The exact starting staged AND working states are reproduced.
        assert _dirty(root) == dirty_before
        assert _staged_diff(root) == staged_before
    finally:
        sp.cleanup_staging(staging)
    assert not staging.path.exists()


def test_carry_over_leaves_parent_repo_untouched_during_delegation(tmp_path):
    root = _init_repo(tmp_path)
    before = _make_dirty_repo(root)
    dirty_before = _dirty(root)

    staging = sp.prepare_staging(root, session_id="ses_2", name="wt",
                                 dirty_policy="carry_over")
    try:
        # The parent is never staged/committed/stashed/reset while the child
        # works in the worktree.
        assert _dirty(root) == dirty_before
        assert (root / "a.txt").read_bytes() == before["a.txt"]
    finally:
        sp.cleanup_staging(staging)


# ---------------------------------------------------------------------------
# 3. unborn git init & non-Git fallback (0 auto-commits)
# ---------------------------------------------------------------------------

def test_unborn_git_init_isolated_staging_no_autocommit(tmp_path):
    root = _init_repo(tmp_path, commit=False)   # git init, no first commit
    (root / "a.txt").write_text("hello\n", encoding="utf-8", newline="\n")

    b = sp.capture_dirty_baseline(root)
    assert b.is_git and not b.has_head and b.head_sha == ""

    # A real worktree cannot be cut from an unborn HEAD: decline clearly.
    with pytest.raises(worktree.WorktreeError) as err:
        worktree.create_session_worktree(root, "wt", session_id="ses_u")
    assert "no commits" in str(err.value)

    # The isolated staging copy fallback works instead.
    staging = sp.prepare_staging(root, session_id="ses_u", name="wt")
    try:
        assert staging.kind == "staging_copy"
        assert staging.base_content["a.txt"] == b"hello\n"
        (staging.path / "a.txt").write_text("child edit\n", encoding="utf-8",
                                            newline="\n")
        diff = sp.extract_child_diff(staging.path, staging.base_content)
        result = sp.patch_back(root, b, diff, child_id="u")
        assert result.ok and result.action == "applied"
        assert (root / "a.txt").read_text(encoding="utf-8") == "child edit\n"
    finally:
        sp.cleanup_staging(staging)

    # 0 auto-commits: the repo still has no HEAD (unborn), and none were made.
    assert _git_rc(root, "rev-parse", "--verify", "HEAD") != 0
    assert _git_rc(root, "rev-list", "--count", "HEAD") != 0
    assert not staging.path.exists()


def test_non_git_directory_staging_copy(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    (root / "x.txt").write_text("x\n", encoding="utf-8")

    b = sp.capture_dirty_baseline(root)
    assert not b.is_git

    staging = sp.prepare_staging(root, session_id="ses_n", name="wt")
    try:
        assert staging.kind == "staging_copy"
        (staging.path / "x.txt").write_text("x changed\n", encoding="utf-8")
        diff = sp.extract_child_diff(staging.path, staging.base_content)
        result = sp.patch_back(root, b, diff, child_id="n")
        assert result.ok and result.action == "applied"
        assert (root / "x.txt").read_text(encoding="utf-8") == "x changed\n"
    finally:
        sp.cleanup_staging(staging)
    assert not staging.path.exists()


# ---------------------------------------------------------------------------
# 4. out-of-scope & secret rejection
# ---------------------------------------------------------------------------

def test_out_of_scope_and_sensitive_rejection(tmp_path):
    root = _init_repo(tmp_path)
    subprocess.run(["git", "mv", "seed.txt", "in.txt"], cwd=root, check=True)
    (root / ".env").write_text("SECRET=1\n", encoding="utf-8")
    (root / "other.txt").write_text("other\n", encoding="utf-8")

    b = sp.capture_dirty_baseline(root)
    staging = sp.prepare_staging(root, session_id="s", name="wt")
    try:
        (staging.path / "in.txt").write_text("in scope edit\n", encoding="utf-8")
        (staging.path / ".env").write_text("SECRET=2\n", encoding="utf-8")
        (staging.path / "other.txt").write_text("out of scope\n", encoding="utf-8")
        diff = sp.extract_child_diff(staging.path, staging.base_content)

        # A scope that covers only in.txt: .env (sensitive) and other.txt
        # (out of scope) must both be refused; in.txt is in scope.
        result = sp.patch_back(root, b, diff, evidence_scope=("in.txt",),
                               child_id="s")
        assert not result.ok and result.action == "conflict"
        kinds = {c.rel: c.kind for c in result.conflicts}
        assert kinds.get("other.txt") == "scope_violation"
        assert ".env" in kinds                      # refused (sensitive or scope)
        assert "in.txt" not in kinds

        # Nothing was written: the parent is unchanged.
        assert (root / "in.txt").read_text(encoding="utf-8") == "seed\n"
        assert (root / ".env").read_text(encoding="utf-8") == "SECRET=1\n"
        assert (root / "other.txt").read_text(encoding="utf-8") == "other\n"
    finally:
        sp.cleanup_staging(staging)


def test_sensitive_path_rejected_even_in_scope(tmp_path):
    root = _init_repo(tmp_path)
    (root / ".env").write_text("SECRET=1\n", encoding="utf-8")

    b = sp.capture_dirty_baseline(root)
    staging = sp.prepare_staging(root, session_id="s", name="wt")
    try:
        (staging.path / ".env").write_text("SECRET=2\n", encoding="utf-8")
        diff = sp.extract_child_diff(staging.path, staging.base_content)
        # No scope restriction: the only reason to refuse .env is sensitivity.
        result = sp.patch_back(root, b, diff, child_id="s")
        assert not result.ok
        assert result.conflicts and result.conflicts[0].kind == "sensitive_path"
        assert (root / ".env").read_text(encoding="utf-8") == "SECRET=1\n"
    finally:
        sp.cleanup_staging(staging)


# ---------------------------------------------------------------------------
# 5. W081: two workers, same file -> conflict, both proposals retained
# ---------------------------------------------------------------------------

def test_two_workers_same_file_conflict_retains_both_proposals(tmp_path):
    root = _init_repo(tmp_path)
    (root / "gen.txt").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "add", "gen.txt"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-qm", "gen"], cwd=root, check=True)

    b = sp.capture_dirty_baseline(root)
    stage_a = sp.prepare_staging(root, session_id="A", name="A")
    stage_b = sp.prepare_staging(root, session_id="B", name="B")
    try:
        (stage_a.path / "gen.txt").write_text("worker A proposal\n",
                                              encoding="utf-8")
        (stage_b.path / "gen.txt").write_text("worker B proposal\n",
                                              encoding="utf-8")
        diff_a = sp.extract_child_diff(stage_a.path, stage_a.base_content)
        diff_b = sp.extract_child_diff(stage_b.path, stage_b.base_content)

        res_a = sp.patch_back(root, b, diff_a, child_id="workerA")
        assert res_a.ok and res_a.action == "applied"
        assert (root / "gen.txt").read_text(encoding="utf-8") == "worker A proposal\n"

        # Worker B's baseline no longer matches the parent: structured conflict,
        # never a clobber.
        res_b = sp.patch_back(root, b, diff_b, child_id="workerB")
        assert not res_b.ok and res_b.action == "conflict"
        assert any(c.kind == "hash_drift" and c.rel == "gen.txt"
                   for c in res_b.conflicts)
        assert (root / "gen.txt").read_text(encoding="utf-8") == "worker A proposal\n"

        # BOTH proposals are retained as recoverable .diff artifacts.
        recovery = root / ".pedacito" / "recovery"
        assert (recovery / "workerA.diff").exists()
        assert (recovery / "workerB.diff").exists()
        assert "worker A proposal" in (recovery / "workerA.diff").read_text(encoding="utf-8")
        assert "worker B proposal" in (recovery / "workerB.diff").read_text(encoding="utf-8")
    finally:
        sp.cleanup_staging(stage_a)
        sp.cleanup_staging(stage_b)
    assert not stage_a.path.exists() and not stage_b.path.exists()


# ---------------------------------------------------------------------------
# 6. worktree cleanup in finally
# ---------------------------------------------------------------------------

def test_worktree_cleanup_in_finally(tmp_path):
    root = _init_repo(tmp_path)
    staging = sp.prepare_staging(root, session_id="ses_c", name="wt")
    assert staging.path.exists() and (staging.path / ".git").exists()
    sp.cleanup_staging(staging)
    assert not staging.path.exists()
    listed = {Path(p).resolve() for p in dict(worktree.list_paths(root))}
    assert staging.path.resolve() not in listed


def test_staging_copy_cleanup_in_finally(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    (root / "x.txt").write_text("x\n", encoding="utf-8")
    staging = sp.prepare_staging(root, session_id="ses_c", name="wt")
    assert staging.kind == "staging_copy" and staging.path.exists()
    sp.cleanup_staging(staging)
    assert not staging.path.exists()


def test_proposal_artifact_survives_cleanup(tmp_path):
    root = _init_repo(tmp_path)
    staging = sp.prepare_staging(root, session_id="ses_d", name="wt")
    try:
        (staging.path / "seed.txt").write_text("edited\n", encoding="utf-8")
        diff = sp.extract_child_diff(staging.path, staging.base_content)
        path = sp.write_proposal_artifact(root, diff, child_id="keep")
    finally:
        sp.cleanup_staging(staging)
    # The worktree is gone, but the recoverable proposal is retained.
    assert not staging.path.exists()
    assert path.exists()


# ---------------------------------------------------------------------------
# 7. Gate G 9F regression: `-uall` untracked directories + 0-byte files
# ---------------------------------------------------------------------------

def test_unborn_git_uall_captures_untracked_directory_files(tmp_path):
    root = _init_repo(tmp_path, commit=False)   # git init, no first commit
    (root / "top.py").write_text("top\n", encoding="utf-8", newline="\n")
    (root / "src").mkdir()
    (root / "src" / "app.py").write_text("app\n", encoding="utf-8",
                                         newline="\n")
    (root / "src" / "__init__.py").write_bytes(b"")   # a real 0-byte file

    b = sp.capture_dirty_baseline(root)
    assert b.is_git and not b.has_head
    # `-uall`: every file inside the untracked src/ directory is captured
    # individually -- never dropped as a bare "src/" entry.
    assert b.working_bytes["src/app.py"] == b"app\n"
    assert b.working_bytes["src/__init__.py"] == b""
    assert b.working_bytes["top.py"] == b"top\n"
    assert "src/" not in b.working_bytes
    assert "src" not in b.working_bytes

    staging = sp.prepare_staging(root, session_id="ses_u2", name="wt")
    try:
        assert staging.kind == "staging_copy"
        assert set(staging.base_content) == {
            "top.py", "src/app.py", "src/__init__.py"}
        assert staging.base_content["src/__init__.py"] == b""
        assert (staging.path / "src" / "app.py").exists()
    finally:
        sp.cleanup_staging(staging)


def test_committed_repo_uall_captures_untracked_directory_files(tmp_path):
    root = _init_repo(tmp_path, commit=True)
    (root / "notes").mkdir()
    (root / "notes" / "todo.txt").write_text("todo\n", encoding="utf-8",
                                             newline="\n")

    b = sp.capture_dirty_baseline(root)
    assert b.is_git and b.has_head
    assert b.working_bytes["notes/todo.txt"] == b"todo\n"
    assert "notes/todo.txt" in b.untracked
    assert "notes/" not in b.working_bytes


def test_isolated_staging_copy_preserves_zero_byte_files(tmp_path):
    root = tmp_path / "project"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "__init__.py").write_bytes(b"")   # 0-byte file
    (root / "main.py").write_text("main\n", encoding="utf-8")

    b = sp.capture_dirty_baseline(root)
    assert not b.is_git
    assert b.working_bytes["pkg/__init__.py"] == b""

    staging = sp.prepare_staging(root, session_id="ses_z", name="wt")
    try:
        assert staging.kind == "staging_copy"
        # The 0-byte file is carried into base_content (never dropped), so a
        # child edit diffs cleanly instead of a spurious hash_drift conflict.
        assert "pkg/__init__.py" in staging.base_content
        assert staging.base_content["pkg/__init__.py"] == b""
        assert (staging.path / "pkg" / "__init__.py").exists()

        (staging.path / "pkg" / "__init__.py").write_text(
            "__version__ = '1.0'\n", encoding="utf-8")
        diff = sp.extract_child_diff(staging.path, staging.base_content)
        assert any(c.rel == "pkg/__init__.py" and c.kind == "modified"
                   for c in diff.changes)

        result = sp.patch_back(root, b, diff, child_id="z")
        assert result.ok and result.action == "applied"
        assert (root / "pkg" / "__init__.py").read_text(
            encoding="utf-8") == "__version__ = '1.0'\n"
    finally:
        sp.cleanup_staging(staging)
