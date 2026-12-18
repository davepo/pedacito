"""WP-A: generated artifacts must never leak into delegated patch-back.

Child-side pytest/ruff runs create ignored cache trees (``.pytest_cache/``,
``.ruff_cache/``, ``__pycache__/``...). Patch-back snapshots filter those on
both the baseline and post-worker side -- respecting Git ignore semantics in
Git-backed staging and conservative cache exclusions for non-Git staging --
while preserving tracked files, carried dirty content, legitimate additions,
renames and deletions. Policy checks and atomic rejection stay intact.
"""
from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import subagent_patchback as sp

pytestmark = pytest.mark.skipif(not shutil.which("git"),
                                reason="git is not installed")


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=str(root), check=True)


def _init_repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "a@b.c")
    _git(root, "config", "user.name", "test")
    _git(root, "config", "core.autocrlf", "false")
    return root


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def test_git_staging_filters_ignored_artifacts_on_both_snapshots(tmp_path):
    root = _init_repo(tmp_path)
    _write(root / ".gitignore",
           ".pytest_cache/\n.ruff_cache/\n__pycache__/\n"
           "*.pyc\n*.log\n*.tmp\n!important.tmp\n")
    _write(root / "src.py", "value = 1\n")
    _write(root / "old.py", "old = True\n")
    _write(root / "seed.txt", "seed\n")
    _write(root / "keep.log", "tracked ignored\n")
    _git(root, "add", ".gitignore", "src.py", "old.py", "seed.txt")
    _git(root, "add", "-f", "keep.log")
    _git(root, "commit", "-qm", "init")

    # Parent dirty state carried into the child worktree: a tracked edit, an
    # untracked addition, and an ignored artifact that must not be carried.
    _write(root / "src.py", "value = 2  # carried\n")
    _write(root / "carried.txt", "carried untracked\n")
    _write(root / ".pytest_cache" / "parent-only", "stale\n")
    _write(root / "scratch.tmp", "ignored parent artifact\n")

    repo_snapshot = sp.snapshot_base(root)
    assert "src.py" in repo_snapshot and "keep.log" in repo_snapshot
    assert "carried.txt" in repo_snapshot
    assert "scratch.tmp" not in repo_snapshot
    assert ".pytest_cache/parent-only" not in repo_snapshot

    staging = sp.prepare_staging(root, session_id="art-1", name="art")
    try:
        assert staging.kind == "worktree"
        base = staging.base_content
        assert base["src.py"] == b"value = 2  # carried\n"
        assert base["carried.txt"] == b"carried untracked\n"
        assert base["keep.log"] == b"tracked ignored\n"
        assert base["seed.txt"] == b"seed\n"
        assert not any(".pytest_cache" in rel or ".ruff_cache" in rel
                       or rel.endswith(".tmp") for rel in base)

        # The child edits tracked + carried files, adds legitimate files,
        # deletes one and renames another...
        _write(staging.path / "src.py", "value = 3  # child\n")
        _write(staging.path / "carried.txt", "carried edited by child\n")
        _write(staging.path / "keep.log", "tracked ignored edited\n")
        _write(staging.path / "added.py", "added = True\n")
        _write(staging.path / "important.tmp", "negated ignore keeps me\n")
        (staging.path / "old.py").rename(staging.path / "renamed.py")
        (staging.path / "seed.txt").unlink()
        # ...while pytest/ruff and other ignored artifacts appear.
        _write(staging.path / ".pytest_cache" / "v" / "cache" / "nodeids",
               "[]\n")
        _write(staging.path / ".pytest_cache" / "CACHEDIR.TAG", "tag\n")
        _write(staging.path / ".ruff_cache" / "0.1" / "index", "cache\n")
        _write(staging.path / "__pycache__" / "src.cpython-312.pyc", "pyc\n")
        _write(staging.path / "scratch.tmp", "ignored child temp\n")
        _write(staging.path / "debug.log", "ignored child log\n")

        diff = sp.extract_child_diff(staging.path, base)
        touched = {c.rel: c.kind for c in diff.changes}
        assert touched == {
            "added.py": "added",
            "carried.txt": "modified",
            "important.tmp": "added",
            "keep.log": "modified",
            "old.py": "deleted",
            "renamed.py": "added",
            "seed.txt": "deleted",
            "src.py": "modified",
        }
        carried = next(c for c in diff.changes if c.rel == "carried.txt")
        assert carried.before_bytes == b"carried untracked\n"
        assert carried.after_bytes == b"carried edited by child\n"

        result = sp.patch_back(root, staging.baseline, diff, child_id="art-1")
        assert result.ok and result.action == "applied"
        assert set(result.applied) == set(touched)
        assert (root / "src.py").read_text(encoding="utf-8") \
            == "value = 3  # child\n"
        assert (root / "carried.txt").read_text(encoding="utf-8") \
            == "carried edited by child\n"
        assert (root / "keep.log").read_text(encoding="utf-8") \
            == "tracked ignored edited\n"
        assert (root / "added.py").read_text(encoding="utf-8") \
            == "added = True\n"
        assert (root / "important.tmp").read_text(encoding="utf-8") \
            == "negated ignore keeps me\n"
        assert (root / "renamed.py").exists() and not (root / "old.py").exists()
        assert not (root / "seed.txt").exists()
        assert not (root / ".ruff_cache").exists()
        assert not (root / "__pycache__").exists()
        # Pre-existing ignored parent artifacts are untouched, not clobbered.
        assert (root / "scratch.tmp").read_text(encoding="utf-8") \
            == "ignored parent artifact\n"
        assert (root / ".pytest_cache" / "parent-only").exists()
        assert not (root / "debug.log").exists()
    finally:
        sp.cleanup_staging(staging)
    assert not staging.path.exists()


def test_git_ignored_sensitive_path_still_policy_rejected(tmp_path):
    root = _init_repo(tmp_path)
    _write(root / ".gitignore", ".env\n.pytest_cache/\n")
    _write(root / "seed.txt", "seed\n")
    _git(root, "add", ".gitignore", "seed.txt")
    _git(root, "commit", "-qm", "init")

    staging = sp.prepare_staging(root, session_id="sec", name="sec")
    try:
        _write(staging.path / "seed.txt", "changed\n")
        _write(staging.path / ".env", "TOKEN=secret\n")
        _write(staging.path / ".pytest_cache" / "x", "cache\n")

        diff = sp.extract_child_diff(staging.path, staging.base_content)
        assert {c.rel for c in diff.changes} == {"seed.txt", ".env"}

        result = sp.patch_back(root, staging.baseline, diff, child_id="sec")
        assert not result.ok and result.action == "conflict"
        assert any(c.rel == ".env" and c.kind == "sensitive_path"
                   for c in result.conflicts)
        assert (root / "seed.txt").read_text(encoding="utf-8") == "seed\n"
        assert not (root / ".env").exists()
    finally:
        sp.cleanup_staging(staging)


def test_non_git_staging_excludes_cache_artifacts_consistently(tmp_path):
    root = tmp_path / "plain"
    root.mkdir()
    _write(root / "app.py", "print('v1')\n")
    # Pre-existing caches in the source tree must not become baseline files
    # that later look deleted by the post-worker snapshot filter.
    _write(root / ".pytest_cache" / "stale", "old\n")
    _write(root / ".ruff_cache" / "stale", "old\n")

    baseline = sp.capture_dirty_baseline(root)
    assert not baseline.is_git
    direct = sp.snapshot_base(root)
    assert set(direct) == {"app.py"}

    staging = sp.prepare_staging(root, session_id="plain", name="plain")
    try:
        assert staging.kind == "staging_copy"
        assert set(staging.base_content) == {"app.py"}
        assert not (staging.path / ".pytest_cache").exists()
        assert not (staging.path / ".ruff_cache").exists()

        _write(staging.path / "app.py", "print('v2')\n")
        _write(staging.path / "new.py", "new = 1\n")
        _write(staging.path / ".pytest_cache" / "v" / "nodeids", "[]\n")
        _write(staging.path / ".ruff_cache" / "index", "cache\n")
        _write(staging.path / "__pycache__" / "app.pyc", "pyc\n")
        _write(staging.path / ".mypy_cache" / "meta.json", "{}\n")

        diff = sp.extract_child_diff(staging.path, staging.base_content)
        assert {c.rel: c.kind for c in diff.changes} == {
            "app.py": "modified",
            "new.py": "added",
        }
        result = sp.patch_back(root, baseline, diff, child_id="plain")
        assert result.ok and result.action == "applied"
        assert (root / "app.py").read_text(encoding="utf-8") == "print('v2')\n"
        assert (root / "new.py").read_text(encoding="utf-8") == "new = 1\n"
        assert not (root / "__pycache__").exists()
        assert not (root / ".mypy_cache").exists()
    finally:
        sp.cleanup_staging(staging)
    assert not staging.path.exists()
