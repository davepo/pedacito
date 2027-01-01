"""WP-5404 worktree lifecycle: pid liveness, owner.pid, diff/merge/cherry-pick,
safe delete, and cross-process orphan pruning."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import worktree

pytestmark = pytest.mark.skipif(not shutil.which("git"),
                                reason="git is not installed")


def _repo(tmp_path: Path) -> Path:
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "a@b.c"], cwd=tmp_path,
                   check=True)
    subprocess.run(["git", "config", "user.name", "test"], cwd=tmp_path,
                   check=True)
    (tmp_path / "a.txt").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "add", "a.txt"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=tmp_path,
                   check=True)
    return tmp_path


def test_create_list_remove_worktree(tmp_path):
    root = _repo(tmp_path)
    dest = worktree.create(root, "demo")
    assert dest.is_dir() and (dest / ".git").exists()
    assert (dest / "a.txt").read_text(encoding="utf-8") == "hi\n"
    listed = {Path(p).resolve() for p in dict(worktree.list_paths(root))}
    assert dest.resolve() in listed
    worktree.remove(root, "demo")
    assert not dest.exists()


def _commit(root: Path, rel: str, content: str, message: str) -> None:
    (root / rel).write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", rel], cwd=root, check=True)
    subprocess.run(["git", "commit", "-qm", message], cwd=root, check=True)


def _dead_pid() -> int:
    """A PID that is no longer alive (a just-reaped child process)."""
    proc = subprocess.Popen([sys.executable, "-c", "pass"],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)
    proc.wait(timeout=10)
    return proc.pid


def _write_owner_pid(wt_dir: Path, pid: int, sid: str) -> None:
    state = wt_dir / ".pedacito" / "sessions_state" / sid
    state.mkdir(parents=True, exist_ok=True)
    worktree.record_owner_pid(state, pid=pid, session_id=sid)


# ---------------------------------------------------------------------------
# is_pid_alive
# ---------------------------------------------------------------------------

def test_is_pid_alive():
    assert worktree.is_pid_alive(0) is False
    assert worktree.is_pid_alive(-1) is False
    assert worktree.is_pid_alive(None) is False
    assert worktree.is_pid_alive("not-a-pid") is False
    assert worktree.is_pid_alive(os.getpid()) is True
    assert worktree.is_pid_alive(_dead_pid()) is False


# ---------------------------------------------------------------------------
# record_owner_pid
# ---------------------------------------------------------------------------

def test_record_owner_pid(tmp_path):
    state = tmp_path / "sessions_state" / "ses_a"
    out = worktree.record_owner_pid(state, pid=12345, session_id="ses_a")
    assert out.name == "owner.pid"
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["pid"] == 12345
    assert data["session_id"] == "ses_a"
    assert isinstance(data["started_at"], float)


def test_record_owner_pid_default_pid(tmp_path):
    state = tmp_path / "sessions_state" / "ses_b"
    out = worktree.record_owner_pid(state, session_id="ses_b")
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["pid"] == os.getpid()
    assert data["session_id"] == "ses_b"


def test_record_owner_pid_in_create_session_worktree(tmp_path):
    root = _repo(tmp_path)
    handle = worktree.create_session_worktree(root, "owner", session_id="ses_own")
    owner = (handle.path / ".pedacito" / "sessions_state" / "ses_own"
             / "owner.pid")
    assert owner.is_file()
    data = json.loads(owner.read_text(encoding="utf-8"))
    assert data["pid"] == os.getpid()
    assert data["session_id"] == "ses_own"


# ---------------------------------------------------------------------------
# diff_worktree
# ---------------------------------------------------------------------------

def test_diff_worktree(tmp_path):
    root = _repo(tmp_path)
    dest = worktree.create(root, "demo")
    _commit(dest, "new.txt", "hello\n", "add new")
    res = worktree.diff_worktree(root, "demo")
    assert res["ok"] is True
    assert res["name"] == "demo"
    assert res["branch"] == "pedacito/demo"
    assert res["base_branch"]
    assert res["files_changed"] == ["new.txt"]
    assert len(res["commits"]) == 1
    assert res["truncated"] is False
    assert "hello" in res["diff"]
    assert res["dirty"] is False


def test_diff_worktree_redacts_secrets(tmp_path):
    root = _repo(tmp_path)
    dest = worktree.create(root, "secret")
    secret = "sk-" + "a" * 30
    _commit(dest, "leak.txt", f"token = {secret}\n", "leak")
    res = worktree.diff_worktree(root, "secret")
    assert res["ok"] is True
    assert secret not in res["diff"]
    assert "REDACTED" in res["diff"]


def test_diff_worktree_missing(tmp_path):
    root = _repo(tmp_path)
    res = worktree.diff_worktree(root, "nope")
    assert res["ok"] is False


# ---------------------------------------------------------------------------
# merge_worktree
# ---------------------------------------------------------------------------

def test_merge_worktree_merge(tmp_path):
    root = _repo(tmp_path)
    dest = worktree.create(root, "merge")
    _commit(dest, "new.txt", "merged\n", "add")
    res = worktree.merge_worktree(root, "merge", strategy="merge")
    assert res.ok is True
    assert res.strategy == "merge"
    assert res.commits_applied == 1
    assert res.deleted_worktree is False
    assert (root / "new.txt").read_text(encoding="utf-8") == "merged\n"


def test_merge_worktree_cherry_pick(tmp_path):
    root = _repo(tmp_path)
    dest = worktree.create(root, "pick")
    _commit(dest, "one.txt", "1\n", "one")
    _commit(dest, "two.txt", "2\n", "two")
    res = worktree.merge_worktree(root, "pick", strategy="cherry-pick")
    assert res.ok is True
    assert res.strategy == "cherry-pick"
    assert res.commits_applied == 2
    assert (root / "one.txt").read_text(encoding="utf-8") == "1\n"
    assert (root / "two.txt").read_text(encoding="utf-8") == "2\n"


def test_merge_worktree_bad_strategy(tmp_path):
    root = _repo(tmp_path)
    worktree.create(root, "x")
    res = worktree.merge_worktree(root, "x", strategy="rebase")
    assert res.ok is False
    assert "strategy" in res.detail


def test_merge_worktree_dirty_main_refusal(tmp_path):
    root = _repo(tmp_path)
    dest = worktree.create(root, "dirtymain")
    _commit(dest, "new.txt", "x\n", "add")
    (root / "a.txt").write_text("dirty\n", encoding="utf-8")
    res = worktree.merge_worktree(root, "dirtymain", strategy="merge")
    assert res.ok is False
    assert "uncommitted" in res.detail
    assert not (root / "new.txt").exists()


def test_merge_worktree_secret_refusal(tmp_path):
    root = _repo(tmp_path)
    dest = worktree.create(root, "secret")
    secret = "sk-" + "b" * 30
    _commit(dest, "leak.txt", f"key = {secret}\n", "leak")
    res = worktree.merge_worktree(root, "secret", strategy="merge")
    assert res.ok is False
    assert "secret" in res.detail.lower()
    assert not (root / "leak.txt").exists()
    res2 = worktree.merge_worktree(root, "secret", strategy="merge",
                                   allow_secrets=True)
    assert res2.ok is True
    assert (root / "leak.txt").exists()


def test_merge_worktree_conflict_clean_abort(tmp_path):
    root = _repo(tmp_path)
    dest = worktree.create(root, "conflict")
    (dest / "a.txt").write_text("worktree version\n", encoding="utf-8")
    subprocess.run(["git", "add", "a.txt"], cwd=dest, check=True)
    subprocess.run(["git", "commit", "-qm", "wt change"], cwd=dest, check=True)
    (root / "a.txt").write_text("main version\n", encoding="utf-8")
    subprocess.run(["git", "add", "a.txt"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-qm", "main change"], cwd=root,
                   check=True)

    res = worktree.merge_worktree(root, "conflict", strategy="merge")
    assert res.ok is False
    assert "a.txt" in res.conflict_files
    assert not worktree.is_dirty(root)
    status = subprocess.run(["git", "status", "--porcelain"], cwd=root,
                            capture_output=True, text=True,
                            encoding="utf-8", errors="replace").stdout
    assert "UU" not in status
    assert (root / "a.txt").read_text(encoding="utf-8") == "main version\n"


def test_merge_worktree_cherry_pick_conflict_abort(tmp_path):
    root = _repo(tmp_path)
    dest = worktree.create(root, "pickconflict")
    (dest / "a.txt").write_text("worktree version\n", encoding="utf-8")
    subprocess.run(["git", "add", "a.txt"], cwd=dest, check=True)
    subprocess.run(["git", "commit", "-qm", "wt change"], cwd=dest, check=True)
    (root / "a.txt").write_text("main version\n", encoding="utf-8")
    subprocess.run(["git", "add", "a.txt"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-qm", "main change"], cwd=root,
                   check=True)

    res = worktree.merge_worktree(root, "pickconflict", strategy="cherry-pick")
    assert res.ok is False
    assert "a.txt" in res.conflict_files
    assert not worktree.is_dirty(root)
    assert (root / "a.txt").read_text(encoding="utf-8") == "main version\n"


def test_merge_worktree_delete_after(tmp_path):
    root = _repo(tmp_path)
    dest = worktree.create(root, "delme")
    _commit(dest, "new.txt", "hello\n", "add")
    res = worktree.merge_worktree(root, "delme", strategy="merge",
                                  delete_after=True)
    assert res.ok is True
    assert res.deleted_worktree is True
    assert not dest.exists()
    assert (root / "new.txt").read_text(encoding="utf-8") == "hello\n"
    assert not worktree.branch_exists(root, "delme")


# ---------------------------------------------------------------------------
# delete_worktree_safe
# ---------------------------------------------------------------------------

def test_delete_worktree_safe(tmp_path):
    root = _repo(tmp_path)
    dest = worktree.create(root, "safe")
    ok, msg = worktree.delete_worktree_safe(root, "safe")
    assert ok is True
    assert not dest.exists()
    assert not worktree.branch_exists(root, "safe")


def test_delete_worktree_safe_missing(tmp_path):
    root = _repo(tmp_path)
    ok, msg = worktree.delete_worktree_safe(root, "nope")
    assert ok is False


def test_delete_worktree_safe_dirty(tmp_path):
    root = _repo(tmp_path)
    dest = worktree.create(root, "dirtywt")
    (dest / "uncommitted.txt").write_text("x\n", encoding="utf-8")
    ok, msg = worktree.delete_worktree_safe(root, "dirtywt", force=False)
    assert ok is False
    assert dest.exists()
    ok, msg = worktree.delete_worktree_safe(root, "dirtywt", force=True)
    assert ok is True
    assert not dest.exists()


# ---------------------------------------------------------------------------
# prune_orphaned_worktrees
# ---------------------------------------------------------------------------

def test_prune_orphaned_worktrees(tmp_path):
    root = _repo(tmp_path)
    wt_base = root / ".pedacito" / "worktrees"

    # Removable: dead owner pid, clean tree.
    rm = worktree.create_session_worktree(root, "rm", session_id="ses_rm")
    _write_owner_pid(rm.path, _dead_pid(), "ses_rm")

    # Live owner pid -> skipped_active.
    live = worktree.create_session_worktree(root, "live", session_id="ses_live")
    _write_owner_pid(live.path, os.getpid(), "ses_live")

    # Dead pid but named in the explicit active set -> skipped_active.
    active_set = worktree.create_session_worktree(root, "set",
                                                  session_id="ses_set")
    _write_owner_pid(active_set.path, _dead_pid(), "ses_set")

    # Dead pid but dirty -> skipped_dirty (until force).
    dirty = worktree.create_session_worktree(root, "dirty",
                                             session_id="ses_dirty")
    _write_owner_pid(dirty.path, _dead_pid(), "ses_dirty")
    (dirty.path / "uncommitted.txt").write_text("x\n", encoding="utf-8")

    # No ownership marker -> skipped_unsafe.
    stranger = wt_base / "stranger"
    stranger.mkdir(parents=True, exist_ok=True)

    rm_name, live_name = rm.path.name, live.path.name
    active_set_name, dirty_name = active_set.path.name, dirty.path.name

    # dry-run: nothing is actually removed.
    res = worktree.prune_orphaned_worktrees(
        root, active_session_ids={"ses_set"}, dry_run=True)
    assert res.dry_run is True
    assert set(res.removed) == {rm_name}
    assert set(res.skipped_active) == {live_name, active_set_name}
    assert set(res.skipped_dirty) == {dirty_name}
    assert "stranger" in res.skipped_unsafe
    assert rm.path.exists() and live.path.exists() and dirty.path.exists()

    # Real prune: dead-pid clean tree removed, the rest preserved.
    res2 = worktree.prune_orphaned_worktrees(
        root, active_session_ids={"ses_set"})
    assert rm_name in res2.removed
    assert not rm.path.exists()
    assert live_name in res2.skipped_active
    assert live.path.exists()
    assert active_set_name in res2.skipped_active
    assert active_set.path.exists()
    assert dirty_name in res2.skipped_dirty
    assert dirty.path.exists()

    # Force removes the dirty orphan too.
    res3 = worktree.prune_orphaned_worktrees(
        root, active_session_ids={"ses_set"}, force=True)
    assert dirty_name in res3.removed
    assert not dirty.path.exists()
    assert live_name in res3.skipped_active
    assert live.path.exists()
