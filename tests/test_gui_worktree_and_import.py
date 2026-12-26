"""WP-5404b / WP-5405b: GUI worktree routes (list, diff, merge, delete, prune)
and the `@session:` import-summary route."""
from __future__ import annotations

import shutil
import subprocess
import sys

import pytest

from pedacito import config as config_mod
from pedacito import session_store, worktree
from pedacito.gui import core
from test_gui import gui  # noqa: F401  (the shared server fixture)

pytestmark = pytest.mark.skipif(not shutil.which("git"),
                                reason="git is not installed")


def _repo(path):
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.email", "a@b.c"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "test"], cwd=path, check=True)
    (path / "a.txt").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "add", "a.txt"], cwd=path, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=path, check=True)
    return path


def _commit(root, rel, content, message):
    (root / rel).write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", rel], cwd=root, check=True)
    subprocess.run(["git", "commit", "-qm", message], cwd=root, check=True)


def _dead_pid():
    proc = subprocess.Popen([sys.executable, "-c", "pass"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    proc.wait(timeout=10)
    return proc.pid


@pytest.fixture
def project(gui, tmp_path):  # noqa: F811
    repo = _repo(tmp_path / "proj")
    core.STATE.root = repo
    yield repo
    core.STATE.root = None


def test_list_worktrees_reports_name_branch_and_dirty(gui, project):  # noqa: F811
    worktree.create(project, "alpha")
    status, body = gui.get("/api/worktrees")
    assert status == 200 and body["ok"] is True
    assert [w["name"] for w in body["worktrees"]] == ["alpha"]
    row = body["worktrees"][0]
    assert row["branch"] == "pedacito/alpha"
    assert row["dirty"] is False


def test_list_worktrees_needs_an_open_project(gui):  # noqa: F811
    core.STATE.root = None
    status, body = gui.get("/api/worktrees")
    assert status == 400 and body["ok"] is False


def test_list_worktrees_non_git_project_is_empty_not_error(gui, tmp_path):  # noqa: F811
    plain = tmp_path / "plain-folder"
    plain.mkdir()
    core.STATE.root = plain
    try:
        status, body = gui.get("/api/worktrees")
        assert status == 200 and body["ok"] is True
        assert body["worktrees"] == [] and body["count"] == 0
    finally:
        core.STATE.root = None


def test_diff_returns_changed_files_and_patch(gui, project):  # noqa: F811
    dest = worktree.create(project, "beta")
    _commit(dest, "new.txt", "merged\n", "add")
    status, body = gui.get("/api/worktrees/beta/diff")
    assert status == 200 and body["ok"] is True
    assert body["files_changed"] == ["new.txt"]
    assert len(body["commits"]) == 1
    assert "+merged" in body["diff"]


def test_diff_unknown_worktree_is_404(gui, project):  # noqa: F811
    status, body = gui.get("/api/worktrees/nope/diff")
    assert status == 404 and body["ok"] is False


def test_merge_with_delete_after_removes_worktree_and_branch(gui, project):  # noqa: F811
    dest = worktree.create(project, "gamma")
    _commit(dest, "gamma.txt", "g\n", "g")
    status, body = gui.post("/api/worktrees/gamma/merge", {
        "strategy": "merge", "delete_after": True,
        "allow_secrets": False, "target_branch": ""})
    assert status == 200 and body["ok"] is True
    assert body["deleted_worktree"] is True
    assert body["commits_applied"] == 1
    assert (project / "gamma.txt").read_text(encoding="utf-8") == "g\n"
    assert not dest.exists()
    assert not worktree.branch_exists(project, "gamma")


def test_merge_refused_on_dirty_main_repo_is_409(gui, project):  # noqa: F811
    dest = worktree.create(project, "dirtymain")
    _commit(dest, "d.txt", "d\n", "d")
    (project / "a.txt").write_text("edited\n", encoding="utf-8")
    status, body = gui.post("/api/worktrees/dirtymain/merge", {"strategy": "merge"})
    assert status == 409 and body["ok"] is False
    assert not (project / "d.txt").exists()


def test_merge_secret_refusal_ignores_a_client_override(gui, project):  # noqa: F811
    dest = worktree.create(project, "leaky")
    _commit(dest, "leak.txt", f"key = {'sk-' + 'b' * 30}\n", "leak")
    status, body = gui.post("/api/worktrees/leaky/merge", {
        "strategy": "merge", "allow_secrets": True})
    assert status == 409 and body["ok"] is False
    assert "secret" in body["detail"].lower()
    assert not (project / "leak.txt").exists()


def test_cherry_pick_strategy_applies_the_commit(gui, project):  # noqa: F811
    dest = worktree.create(project, "pick")
    _commit(dest, "one.txt", "1\n", "one")
    status, body = gui.post("/api/worktrees/pick/merge", {"strategy": "cherry-pick"})
    assert status == 200 and body["ok"] is True
    assert body["strategy"] == "cherry-pick"
    assert (project / "one.txt").read_text(encoding="utf-8") == "1\n"


def test_merge_rejects_an_unknown_strategy(gui, project):  # noqa: F811
    worktree.create(project, "odd")
    status, body = gui.post("/api/worktrees/odd/merge", {"strategy": "rebase"})
    assert status == 400 and body["ok"] is False


def test_delete_clean_worktree(gui, project):  # noqa: F811
    dest = worktree.create(project, "delta")
    status, body = gui.post("/api/worktrees/delta/delete",
                            {"force": False, "delete_branch": True})
    assert status == 200 and body["ok"] is True
    assert not dest.exists()
    assert not worktree.branch_exists(project, "delta")


def test_delete_dirty_worktree_refused_then_forced(gui, project):  # noqa: F811
    dest = worktree.create(project, "eps")
    (dest / "uncommitted.txt").write_text("x\n", encoding="utf-8")
    status, body = gui.post("/api/worktrees/eps/delete", {"force": False})
    assert status == 409 and body["ok"] is False
    assert dest.exists()
    status, body = gui.post("/api/worktrees/eps/delete", {"force": True})
    assert status == 200 and body["ok"] is True
    assert not dest.exists()


def test_prune_dry_run_then_real_prune_of_a_dead_owner(gui, project):  # noqa: F811
    orphan = worktree.create_session_worktree(project, "rm", session_id="ses_rm")
    state = orphan.path / ".pedacito" / "sessions_state" / "ses_rm"
    state.mkdir(parents=True, exist_ok=True)
    worktree.record_owner_pid(state, pid=_dead_pid(), session_id="ses_rm")

    status, body = gui.post("/api/worktrees/prune", {"dry_run": True, "force": False})
    assert status == 200 and body["ok"] is True
    assert body["dry_run"] is True
    assert orphan.path.name in body["removed"]
    assert orphan.path.exists()

    status, body = gui.post("/api/worktrees/prune", {"dry_run": False, "force": False})
    assert status == 200 and body["ok"] is True
    assert orphan.path.name in body["removed"]
    assert not orphan.path.exists()


def test_worktree_post_routes_refuse_a_foreign_origin(gui, project):  # noqa: F811
    worktree.create(project, "csrf")
    status, _h, _data = gui.req("POST", "/api/worktrees/csrf/delete", {"force": False},
                                headers={"Origin": "http://evil.example"})
    assert status == 403
    assert worktree.branch_exists(project, "csrf")


def test_worktree_post_routes_refuse_malformed_json(gui, project):  # noqa: F811
    worktree.create(project, "strict")
    status, _h, _data = gui.req("POST", "/api/worktrees/strict/delete", raw=b"{not json")
    assert status == 400
    assert worktree.branch_exists(project, "strict")


def _seed_closed_session(store, sid, title):
    store.create_session(session_id=sid, title=title, mode="task")
    store.append_turn(sid, "user", "Refactor the login flow")
    store.append_turn(sid, "assistant",
                      f"Finished. Key was sk-{'c' * 30} and it is rotated.")


def test_import_summary_is_bounded_and_redacted(gui, project):  # noqa: F811
    with session_store.SessionStore(project) as store:
        _seed_closed_session(store, "ses_closed01", "Auth refactor")
    status, body = gui.post("/api/sessions/ses_closed01/import-summary", {})
    assert status == 200 and body["ok"] is True
    assert body["session_id"] == "ses_closed01"
    assert body["title"] == "Auth refactor"
    assert body["mode"] == "task"
    assert "Refactor the login flow" in body["summary"]
    assert "c" * 30 not in body["summary"]
    assert body["char_count"] == len(body["summary"])
    assert body["truncated"] is False


def test_import_summary_honours_max_chars(gui, project):  # noqa: F811
    with session_store.SessionStore(project) as store:
        _seed_closed_session(store, "ses_closed02", "Long one")
    status, body = gui.post("/api/sessions/ses_closed02/import-summary", {"max_chars": 120})
    assert status == 200
    assert body["char_count"] <= 120
    assert body["truncated"] is True


def test_import_summary_unknown_session_is_404(gui, project):  # noqa: F811
    status, body = gui.post("/api/sessions/ses_missing99/import-summary", {})
    assert status == 404 and body["ok"] is False


def test_import_summary_falls_back_to_the_global_store(gui, project, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", tmp_path / "state")
    with session_store.SessionStore(None) as store:
        _seed_closed_session(store, "ses_global01", "Global note")
    status, body = gui.post("/api/sessions/ses_global01/import-summary", {})
    assert status == 200 and body["ok"] is True
    assert body["title"] == "Global note"
