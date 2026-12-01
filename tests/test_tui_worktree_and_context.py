"""WP-5404b-tui / WP-5405b-tui: `/worktree` and `/context` in the TUI.

Every git test builds a throwaway `git init` repo under ``tmp_path``; the TUI
runs headless into an in-memory stream, so the same tests run on POSIX and
Windows CI and nothing here touches the developer's checkout.
"""

from __future__ import annotations

import io
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import config as config_mod  # noqa: E402
from pedacito import session_store, worktree  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.tui import TuiSession  # noqa: E402

pytestmark = pytest.mark.skipif(not shutil.which("git"),
                                reason="git is not installed")


def _cfg() -> Config:
    cfg = Config()
    cfg.model = "qwen3-coder"
    cfg.active_profile = "default"
    cfg.context_tokens = 32768
    cfg.check_for_updates = False
    return cfg


def _session(root: Path) -> TuiSession:
    return TuiSession(root, _cfg(), headless=True, width=110, height=30,
                      stdout=io.StringIO())


def _text(session: TuiSession) -> str:
    return "\n".join(line for _kind, line in session.transcript)


def _kind_text(session: TuiSession, kind: str) -> str:
    return "\n".join(line for entry_kind, line in session.transcript
                     if entry_kind == kind)


def _repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.email", "a@b.c"], cwd=path,
                   check=True)
    subprocess.run(["git", "config", "user.name", "test"], cwd=path,
                   check=True)
    (path / "a.txt").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "add", "a.txt"], cwd=path, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=path, check=True)
    return path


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


def _seed_session(root: Path, title: str = "Login refactor"):
    with session_store.SessionStore(root) as store:
        rec = store.create_session(title=title, mode="ask",
                                   git_branch="feat/login")
        store.append_turn(rec.session_id, "user",
                          "Please fix the login bug in auth.py.")
        store.append_turn(rec.session_id, "tool",
                          "RAW TOOL DUMP " + ("x" * 5000))
        store.append_turn(rec.session_id, "assistant",
                          "Use PKCE for the OAuth exchange.")
        expected = store.distill_summary(rec.session_id)
    return rec, expected


# --------------------------------------------------------------------------- #
# /context
# --------------------------------------------------------------------------- #

def test_context_import_pins_summary_and_lists_it(tmp_path):
    root = _repo(tmp_path)
    rec, expected = _seed_session(root)
    ref = f"session:{rec.session_id}"

    session = _session(root)
    try:
        session.handle_line(f"/context import {rec.session_id}")
        assert session.pins == [ref]
        assert session.cfg._pinned_refs == [ref]

        receipt = _kind_text(session, "receipt")
        assert "Login refactor" in receipt
        assert str(expected["char_count"]) in receipt
        assert ref in receipt
        # The receipt is concise; the raw summary never lands in the log.
        assert "RAW TOOL DUMP" not in receipt

        # Importing the same session again (even as a full pin ref) must not
        # duplicate the pin.
        session.handle_line(f"/context import @session:{rec.session_id}")
        assert session.pins == [ref]

        session.transcript.clear()
        session.handle_line("/context list")
        listing = _text(session)
        assert ref in listing
        assert "*" in listing
    finally:
        session.close()


def test_context_import_unknown_id_is_a_clean_error(tmp_path):
    root = _repo(tmp_path)
    session = _session(root)
    try:
        session.handle_line("/context import ses_does_not_exist")
        assert session.pins == []
        errors = _kind_text(session, "error")
        assert "no session matches" in errors
        assert "ses_does_not_exist" in errors
    finally:
        session.close()


def test_context_import_falls_back_to_the_global_store(tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", tmp_path / "state")
    with session_store.SessionStore(None) as store:
        rec = store.create_session(title="Global decisions", mode="chat")
        store.append_turn(rec.session_id, "assistant",
                          "Adopt SQLite WAL everywhere.")
        expected = store.distill_summary(rec.session_id)

    root = _repo(tmp_path / "proj")
    session = _session(root)
    try:
        session.handle_line(f"/context import {rec.session_id}")
        assert session.pins == [f"session:{rec.session_id}"]
        receipt = _kind_text(session, "receipt")
        assert "Global decisions" in receipt
        assert str(expected["char_count"]) in receipt
    finally:
        session.close()


# --------------------------------------------------------------------------- #
# /worktree
# --------------------------------------------------------------------------- #

def test_worktree_list_and_diff(tmp_path):
    root = _repo(tmp_path)
    dest = worktree.create(root, "diff")
    _commit(dest, "new.txt", "hello diff\n", "add new")

    session = _session(root)
    try:
        session.handle_line("/worktree list")
        listing = _text(session)
        assert "pedacito/diff" in listing
        assert dest.name in listing

        session.transcript.clear()
        session.handle_line("/worktree diff diff")
        diff_text = _text(session)
        assert "new.txt" in diff_text
        assert "1 file(s)" in diff_text
        assert "1 commit(s)" in diff_text
        assert "hello diff" in diff_text
    finally:
        session.close()


def test_worktree_merge_with_delete_after(tmp_path):
    root = _repo(tmp_path)
    dest = worktree.create(root, "merge")
    _commit(dest, "merged.txt", "merged\n", "add merged")

    session = _session(root)
    try:
        session.handle_line("/worktree merge merge --delete-after")
        receipt = _kind_text(session, "receipt")
        assert "applied 1 commit(s)" in receipt
        assert "deleted" in receipt
        assert (root / "merged.txt").read_text(encoding="utf-8") == "merged\n"
        assert not dest.exists()
        assert not worktree.branch_exists(root, "merge")
    finally:
        session.close()


def test_worktree_cherry_pick_applies_every_commit(tmp_path):
    root = _repo(tmp_path)
    dest = worktree.create(root, "pick")
    _commit(dest, "one.txt", "1\n", "one")
    _commit(dest, "two.txt", "2\n", "two")

    session = _session(root)
    try:
        session.handle_line("/worktree cherry-pick pick")
        receipt = _kind_text(session, "receipt")
        assert "cherry-pick pick" in receipt
        assert "applied 2 commit(s)" in receipt
        assert (root / "one.txt").read_text(encoding="utf-8") == "1\n"
        assert (root / "two.txt").read_text(encoding="utf-8") == "2\n"
    finally:
        session.close()


def test_worktree_delete_refuses_dirty_then_honours_force(tmp_path):
    root = _repo(tmp_path)
    dest = worktree.create(root, "del")
    (dest / "uncommitted.txt").write_text("x\n", encoding="utf-8")

    session = _session(root)
    try:
        session.handle_line("/worktree delete del")
        assert dest.exists()
        assert "uncommitted changes" in _kind_text(session, "error")

        session.transcript.clear()
        session.handle_line("/worktree delete del --force")
        assert not dest.exists()
        assert "removed worktree 'del'" in _kind_text(session, "receipt")
    finally:
        session.close()


def test_worktree_prune_dry_run_lists_orphans_without_removing(tmp_path):
    root = _repo(tmp_path)
    orphan = worktree.create_session_worktree(root, "orphan",
                                              session_id="ses_orphan")
    worktree.record_owner_pid(orphan.state_path, pid=_dead_pid(),
                              session_id="ses_orphan")

    session = _session(root)
    try:
        session.handle_line("/worktree prune --dry-run")
        receipt = _kind_text(session, "receipt")
        assert "prune-worktrees (dry run)" in receipt
        assert "removed 1 worktree(s)" in receipt
        assert orphan.path.name in receipt
        assert orphan.path.exists()
    finally:
        session.close()
