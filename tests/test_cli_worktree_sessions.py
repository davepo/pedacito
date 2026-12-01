"""WP-5404b-cli: the `pdc sessions` wiring for worktree prune/diff/merge/
cherry-pick/delete.

Every test builds a throwaway `git init` repo under ``tmp_path`` and drives the
real CLI surface via ``cli.main``; nothing here touches the developer's checkout
and nothing is pushed.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import cli  # noqa: E402
from pedacito import worktree  # noqa: E402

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
    subprocess.run(["git", "commit", "-qm", "init"], cwd=tmp_path, check=True)
    return tmp_path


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


def _run(argv):
    return cli.main(argv)


def _out(capsys):
    return capsys.readouterr().out


# --------------------------------------------------------------------------- #
# prune-worktrees
# --------------------------------------------------------------------------- #

def test_sessions_prune_worktrees_dry_run_json(tmp_path, capsys):
    root = _repo(tmp_path)
    handle = worktree.create_session_worktree(root, "orphan",
                                              session_id="ses_orphan")
    # Overwrite the live owner.pid with a dead pid so the worktree is orphaned.
    state = handle.path / ".pedacito" / "sessions_state" / "ses_orphan"
    worktree.record_owner_pid(state, pid=_dead_pid(), session_id="ses_orphan")

    code = _run(["sessions", "prune-worktrees", "--dry-run", "--json",
                 "--project", str(root)])
    assert code == 0
    payload = json.loads(_out(capsys))
    assert payload["ok"] is True
    assert payload["dry_run"] is True
    assert handle.path.name in payload["removed"]
    # Dry run must not remove anything.
    assert handle.path.exists()


def test_sessions_prune_worktrees_actual(tmp_path, capsys):
    root = _repo(tmp_path)
    handle = worktree.create_session_worktree(root, "orphan",
                                              session_id="ses_orphan")
    state = handle.path / ".pedacito" / "sessions_state" / "ses_orphan"
    worktree.record_owner_pid(state, pid=_dead_pid(), session_id="ses_orphan")
    name = handle.path.name

    code = _run(["sessions", "prune-worktrees", "--json",
                 "--project", str(root)])
    assert code == 0
    payload = json.loads(_out(capsys))
    assert payload["ok"] is True
    assert payload["dry_run"] is False
    assert name in payload["removed"]
    assert not handle.path.exists()
    assert not worktree.branch_exists(root, name)


def test_sessions_prune_worktrees_human_summary(tmp_path, capsys):
    root = _repo(tmp_path)
    handle = worktree.create_session_worktree(root, "orphan",
                                              session_id="ses_orphan")
    state = handle.path / ".pedacito" / "sessions_state" / "ses_orphan"
    worktree.record_owner_pid(state, pid=_dead_pid(), session_id="ses_orphan")

    code = _run(["sessions", "prune-worktrees", "--dry-run",
                 "--project", str(root)])
    assert code == 0
    out = _out(capsys)
    assert "removed 1 worktree(s)" in out
    assert "skipped 0 active, 0 dirty, 0 unsafe" in out


# --------------------------------------------------------------------------- #
# worktree diff
# --------------------------------------------------------------------------- #

def test_sessions_worktree_diff_json(tmp_path, capsys):
    root = _repo(tmp_path)
    worktree.create(root, "diff")
    dest = root / ".pedacito" / "worktrees" / "diff"
    _commit(dest, "new.txt", "hello\n", "add new")

    code = _run(["sessions", "worktree", "diff", "diff", "--json",
                 "--project", str(root)])
    assert code == 0
    payload = json.loads(_out(capsys))
    assert payload["ok"] is True
    assert payload["name"] == "diff"
    assert payload["branch"] == "pedacito/diff"
    assert payload["files_changed"] == ["new.txt"]
    assert len(payload["commits"]) == 1
    assert "hello" in payload["diff"]


def test_sessions_worktree_diff_missing_arg(tmp_path, capsys):
    root = _repo(tmp_path)
    code = _run(["sessions", "worktree", "diff", "--project", str(root)])
    assert code == 2
    assert "usage" in capsys.readouterr().err


# --------------------------------------------------------------------------- #
# worktree merge / cherry-pick
# --------------------------------------------------------------------------- #

def test_sessions_worktree_merge_delete_after_json(tmp_path, capsys):
    root = _repo(tmp_path)
    worktree.create(root, "merge")
    dest = root / ".pedacito" / "worktrees" / "merge"
    _commit(dest, "new.txt", "merged\n", "add")

    code = _run(["sessions", "worktree", "merge", "merge",
                 "--delete-after", "--json", "--project", str(root)])
    assert code == 0
    payload = json.loads(_out(capsys))
    assert payload["ok"] is True
    assert payload["strategy"] == "merge"
    assert payload["commits_applied"] == 1
    assert payload["deleted_worktree"] is True
    assert (root / "new.txt").read_text(encoding="utf-8") == "merged\n"
    assert not dest.exists()
    assert not worktree.branch_exists(root, "merge")


def test_sessions_worktree_cherry_pick_json(tmp_path, capsys):
    root = _repo(tmp_path)
    worktree.create(root, "pick")
    dest = root / ".pedacito" / "worktrees" / "pick"
    _commit(dest, "one.txt", "1\n", "one")
    _commit(dest, "two.txt", "2\n", "two")

    code = _run(["sessions", "worktree", "cherry-pick", "pick", "--json",
                 "--project", str(root)])
    assert code == 0
    payload = json.loads(_out(capsys))
    assert payload["ok"] is True
    assert payload["strategy"] == "cherry-pick"
    assert payload["commits_applied"] == 2
    assert (root / "one.txt").read_text(encoding="utf-8") == "1\n"
    assert (root / "two.txt").read_text(encoding="utf-8") == "2\n"


def test_sessions_worktree_merge_secret_refused(tmp_path, capsys):
    root = _repo(tmp_path)
    worktree.create(root, "secret")
    dest = root / ".pedacito" / "worktrees" / "secret"
    secret = "sk-" + "b" * 30
    _commit(dest, "leak.txt", f"key = {secret}\n", "leak")

    code = _run(["sessions", "worktree", "merge", "secret", "--json",
                 "--project", str(root)])
    assert code == 1
    payload = json.loads(_out(capsys))
    assert payload["ok"] is False
    assert "secret" in payload["detail"].lower()
    assert not (root / "leak.txt").exists()

    code = _run(["sessions", "worktree", "merge", "secret",
                 "--allow-secrets", "--json", "--project", str(root)])
    assert code == 0
    payload = json.loads(_out(capsys))
    assert payload["ok"] is True
    assert (root / "leak.txt").exists()


# --------------------------------------------------------------------------- #
# worktree delete
# --------------------------------------------------------------------------- #

def test_sessions_worktree_delete_json(tmp_path, capsys):
    root = _repo(tmp_path)
    worktree.create(root, "del")
    dest = root / ".pedacito" / "worktrees" / "del"

    code = _run(["sessions", "worktree", "delete", "del", "--json",
                 "--project", str(root)])
    assert code == 0
    payload = json.loads(_out(capsys))
    assert payload["ok"] is True
    assert not dest.exists()
    assert not worktree.branch_exists(root, "del")


def test_sessions_worktree_delete_keep_branch(tmp_path, capsys):
    root = _repo(tmp_path)
    worktree.create(root, "keep")
    dest = root / ".pedacito" / "worktrees" / "keep"

    code = _run(["sessions", "worktree", "delete", "keep", "--keep-branch",
                 "--json", "--project", str(root)])
    assert code == 0
    payload = json.loads(_out(capsys))
    assert payload["ok"] is True
    assert not dest.exists()
    assert worktree.branch_exists(root, "keep")


def test_sessions_worktree_delete_missing(tmp_path, capsys):
    root = _repo(tmp_path)
    code = _run(["sessions", "worktree", "delete", "nope", "--json",
                 "--project", str(root)])
    assert code == 1
    payload = json.loads(_out(capsys))
    assert payload["ok"] is False


def test_sessions_worktree_unknown_subcommand(tmp_path, capsys):
    root = _repo(tmp_path)
    code = _run(["sessions", "worktree", "rebase", "x", "--project",
                 str(root)])
    assert code == 2
    assert "unknown worktree subcommand" in capsys.readouterr().err
