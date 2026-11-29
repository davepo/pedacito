"""Offline tests for the CI helpers and the post-PR watcher (WP-5201).

Everything runs against temporary repositories with injected ``gh`` readers and
model runners. No network, no ``gh``/``glab`` install and no ``git push`` is
needed: the safety tests assert that the production sources never issue one.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import ci_workflows as ci  # noqa: E402
from pedacito import pr_watch, worktree  # noqa: E402


def _git(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], cwd=str(root), capture_output=True, text=True,
        encoding="utf-8", errors="replace", shell=False)


def _repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=str(root),
                   check=True, capture_output=True, text=True,
                   encoding="utf-8", errors="replace")
    assert _git(root, "config", "user.email", "test@example.com").returncode == 0
    assert _git(root, "config", "user.name", "Pedacito Test").returncode == 0
    (root / "README.md").write_text("# demo\n", encoding="utf-8")
    assert _git(root, "add", "README.md").returncode == 0
    assert _git(root, "commit", "-m", "chore: initial commit").returncode == 0
    return root


ISSUE = {
    "number": 42,
    "title": "Login times out",
    "body": "The login form times out after 30 seconds.",
    "url": "https://example.test/issues/42",
    "labels": [{"name": "bug"}],
}


# --------------------------------------------------------------------------
# CLI wiring
# --------------------------------------------------------------------------

def test_new_commands_are_registered_with_the_documented_flags():
    from pedacito.cli import build_parser

    parser = build_parser()
    sub = next(action for action in parser._actions
               if action.__class__.__name__ == "_SubParsersAction")
    assert {"issue", "review", "fix-ci"} <= set(sub.choices)

    issue = parser.parse_args(["issue", "42", ".", "--apply", "--branch",
                               "fix-42", "--dry-run", "--json"])
    assert issue.cmd == "issue" and issue.ref == "42" and issue.project == "."
    assert issue.apply and issue.branch == "fix-42" and issue.dry_run and issue.json

    review = parser.parse_args(["review", ".", "--pr", "17", "--post",
                                "--no-model", "--json"])
    assert review.cmd == "review" and review.pr == "17" and review.post
    assert review.no_model and review.json

    fix = parser.parse_args(["fix-ci", ".", "--run-id", "123", "--worktree",
                             "--dry-run", "--json"])
    assert fix.cmd == "fix-ci" and fix.run_id == "123" and fix.worktree

    watch = parser.parse_args(["pr", "--watch", "--pr", "17", "--once",
                               "--interval", "5", "--max-cycles", "2",
                               "--max-cost", "0.25", "--json"])
    assert watch.cmd == "pr" and watch.watch and watch.pr == "17"
    assert watch.once and watch.interval == 5.0 and watch.max_cycles == 2
    assert watch.max_cost == 0.25 and watch.json


def test_command_handlers_are_exported():
    from pedacito.cli import cmd_ops

    for name in ("_cmd_issue", "_cmd_review", "_cmd_fix_ci", "_cmd_pr_watch"):
        assert name in cmd_ops.__all__
        assert callable(getattr(cmd_ops, name))


# --------------------------------------------------------------------------
# issue -> task
# --------------------------------------------------------------------------

def test_issue_dry_run_prepares_the_task_without_writing(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    result = ci.run_issue_to_pr(
        root, "42", dry_run=True,
        gh_reader=lambda _root, _ref: dict(ISSUE))
    assert result["ok"] and result["pushed"] is False
    assert result["issue"]["number"] == 42
    assert "Login times out" in result["task"]
    assert "Do not push" in result["task"]
    assert not (root / ".pedacito").exists()


def test_issue_apply_creates_the_branch_and_runs_one_bounded_task(tmp_path):
    root = _repo(tmp_path)
    calls: list[dict] = []

    def runner(path, task, *, apply, max_minutes=10.0):
        calls.append({"path": Path(path), "task": task, "apply": apply})
        return {"ok": True, "reply": "done"}

    result = ci.run_issue_to_pr(
        root, "42", apply=True, branch="fix-42",
        gh_reader=lambda _root, _ref: dict(ISSUE), runner=runner)
    assert result["ok"] and result["pushed"] is False
    assert result["branch"] == "fix-42"
    assert _git(root, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() == "fix-42"
    assert len(calls) == 1 and calls[0]["apply"] is True
    assert calls[0]["path"] == root


def test_issue_refuses_an_option_injection(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    with pytest.raises(ci.CiError):
        ci.run_issue_to_pr(root, "--rm-rf", dry_run=True,
                           gh_reader=lambda _r, _ref: dict(ISSUE))


# --------------------------------------------------------------------------
# review
# --------------------------------------------------------------------------

def test_review_is_redacted_and_never_posts_in_a_dry_run(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    token = "ghp_" + "a" * 36
    diff = (
        "diff --git a/app.py b/app.py\n"
        "+++ b/app.py\n"
        "@@ -0,0 +1,2 @@\n"
        "+API_KEY = \"" + token + "\"\n"
        "+print('hello')\n"
    )
    result = ci.run_review_pr(
        root, base="main", no_model=True, dry_run=True,
        diff_reader=lambda _root, _pr, _base: diff)
    assert result["ok"] and result["files"] == ["app.py"]
    assert result["added"] == 2 and result["removed"] == 0
    assert result["secret_findings"]
    assert result["posted"] is False and result["pushed"] is False
    assert token not in json.dumps(result)
    assert "Pedacito review" in result["body"]


def test_review_post_uses_the_injected_poster(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    posted: list[str] = []

    def poster(_root, pr, body):
        posted.append(pr)
        assert "Pedacito review" in body
        return {"ok": True}

    result = ci.run_review_pr(
        root, pr="17", post=True, no_model=True,
        diff_reader=lambda _r, _p, _b: "diff --git a/x.py b/x.py\n+++ b/x.py\n",
        poster=poster)
    assert result["posted"] is True and posted == ["17"]


def test_review_post_requires_a_pr_number(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    with pytest.raises(ci.CiError):
        ci.run_review_pr(root, post=True, no_model=True,
                         diff_reader=lambda _r, _p, _b: "")


# --------------------------------------------------------------------------
# fix-ci
# --------------------------------------------------------------------------

def test_fix_ci_dry_run_writes_a_redacted_proposal(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    (root / "ci.log").write_text("FAILED tests/test_a.py: assert 1 == 2\n",
                                 encoding="utf-8")
    result = ci.run_fix_ci(root, log_file="ci.log", dry_run=True)
    assert result["ok"] and result["pushed"] is False
    proposal = Path(result["proposal"])
    assert proposal.is_file()
    data = json.loads(proposal.read_text(encoding="utf-8"))
    assert data["action"] == "fix-ci" and data["dry_run"] is True
    assert "FAILED tests/test_a.py" in data["task"]
    assert not (root / "ci.log").is_symlink()


def test_fix_ci_refuses_a_path_outside_the_project(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    with pytest.raises(ci.CiError):
        ci.run_fix_ci(root, log_file="../outside.log", dry_run=True)


def test_fix_ci_without_worktree_is_analysis_only(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    result = ci.run_fix_ci(
        root, log_reader=lambda *_a, **_k: ("boom", "injected"))
    assert result["needs_worktree"] is True
    assert result["worktree"] is None
    assert Path(result["proposal"]).is_file()


def test_fix_ci_worktree_stages_the_fix_and_never_pushes(tmp_path, monkeypatch):
    root = _repo(tmp_path)

    def fake_runner(path, task, *, apply, max_minutes=10.0, max_cost=0.0,
                    timeout=None):
        (Path(path) / "fixed.txt").write_text("fixed\n", encoding="utf-8")
        return {"ok": True, "reply": "fixed"}

    monkeypatch.setattr(ci, "_default_agent_runner", fake_runner)
    try:
        result = ci.run_fix_ci(
            root, log_reader=lambda *_a, **_k: ("FAILED suite", "injected"),
            worktree=True)
        assert result["ok"] and result["pushed"] is False
        dest = Path(result["worktree"])
        assert dest.is_dir() and (dest / "fixed.txt").is_file()
        assert result["branch"].startswith("pedacito/fix-ci-")
        data = json.loads(Path(result["proposal"]).read_text(encoding="utf-8"))
        assert data["pushed"] is False
        assert data["approval"]["required"] is True
        assert "fixed.txt" in data["diff"]
    finally:
        try:
            worktree.remove(root, "fix-ci-local", force=True)
        except worktree.WorktreeError:
            pass


# --------------------------------------------------------------------------
# pr --watch
# --------------------------------------------------------------------------

def _poller(payload):
    return lambda _root, _pr: dict(payload)


def _failed_payload() -> dict:
    return {
        "pr": "7",
        "checks": [{"name": "tests", "state": "FAILURE", "bucket": "fail",
                    "link": "", "description": "pytest failed"}],
        "reviews": [],
        "comments": [],
    }


def test_pr_watch_dry_run_records_a_proposal_and_pushes_nothing(tmp_path):
    result = pr_watch.watch_pr(
        tmp_path, pr="7", once=True, dry_run=True,
        poller=_poller(_failed_payload()))
    assert result["ok"] is True and result["pushed"] is False
    assert result["cycles"] == 1
    assert len(result["failures"]) == 1
    proposal = Path(result["proposals"][0]["proposal"])
    assert proposal.is_file()
    data = json.loads(proposal.read_text(encoding="utf-8"))
    assert data["action"] == "pr-watch" and data["dry_run"] is True
    assert data["reasons"][0]["kind"] == "check"


def test_pr_watch_stops_when_checks_are_green(tmp_path):
    result = pr_watch.watch_pr(
        tmp_path, pr="7", once=False, max_cycles=5,
        poller=_poller({"checks": [{"name": "tests", "state": "SUCCESS"}],
                        "reviews": [], "comments": []}))
    assert result["cycles"] == 1
    assert result["proposals"] == [] and result["pushed"] is False


def test_pr_watch_detects_actionable_review_comments(tmp_path):
    payload = {
        "checks": [],
        "reviews": [{"state": "CHANGES_REQUESTED",
                     "body": "Please fix the failing login test."}],
        "comments": [{"body": "LGTM"}],
    }
    result = pr_watch.watch_pr(
        tmp_path, pr="7", once=True, dry_run=True,
        poller=_poller(payload))
    assert len(result["actionable_reviews"]) == 1
    assert "Please fix" in result["actionable_reviews"][0]["body"]


def test_pr_watch_calls_the_injected_fixer_once(tmp_path):
    calls: list[tuple] = []

    def fixer(root, pr, reasons, *, max_cost=0.0):
        calls.append((pr, len(reasons), max_cost))
        return {"ok": True, "proposal": "p.json", "pushed": False}

    result = pr_watch.watch_pr(
        tmp_path, pr="7", once=True, max_cost=1.5,
        poller=_poller(_failed_payload()), fixer=fixer)
    assert calls == [("7", 1, 1.5)]
    assert result["proposals"][0]["ok"] is True
    assert result["pushed"] is False


def test_default_fixer_creates_an_isolated_worktree(tmp_path, monkeypatch):
    root = _repo(tmp_path)

    def fake_runner(path, task, *, apply, max_minutes=15.0, max_cost=0.0,
                    timeout=None):
        (Path(path) / "login.py").write_text("FIXED = True\n", encoding="utf-8")
        return {"ok": True, "reply": "fixed"}

    monkeypatch.setattr(ci, "_default_agent_runner", fake_runner)
    try:
        result = pr_watch._default_fixer(
            root, "9",
            [{"kind": "check", "name": "tests", "state": "FAILURE",
              "description": "pytest failed"}])
        assert result["ok"] is True and result["pushed"] is False
        dest = Path(result["worktree"])
        assert dest.is_dir() and (dest / "login.py").is_file()
        assert result["branch"] == "pedacito/pr-watch-9"
        data = json.loads(Path(result["proposal"]).read_text(encoding="utf-8"))
        assert data["pushed"] is False
        assert data["approval"]["required"] is True
        assert "login.py" in data["diff"]
        # The project checkout is untouched: isolation is real.
        assert not (root / "login.py").exists()
    finally:
        try:
            worktree.remove(root, "pr-watch-9", force=True)
        except worktree.WorktreeError:
            pass


# --------------------------------------------------------------------------
# hard safety invariants
# --------------------------------------------------------------------------

def test_ci_modules_never_use_shell_true():
    for path in (Path(ci.__file__), Path(pr_watch.__file__)):
        source = path.read_text(encoding="utf-8")
        assert "shell=True" not in source, path


def test_git_push_is_refused_by_the_shared_guard():
    with pytest.raises(ci.CiError):
        ci._guard(["git", "push", "origin", "main"])
    with pytest.raises(ci.CiError):
        ci._guard(["git", "push", "--force", "origin", "main"])
    # A normal read is allowed.
    assert ci._guard(["git", "status", "--porcelain"]) == [
        "git", "status", "--porcelain"]


def test_guard_refuses_force_with_lease():
    # Any argument starting with `--force` (not just the exact `--force`)
    # rewrites history and must be refused.
    with pytest.raises(ci.CiError):
        ci._guard(["git", "push", "--force-with-lease", "origin", "main"])
    with pytest.raises(ci.CiError):
        ci._guard(["git", "--force-with-lease=refs/heads/main"])
    with pytest.raises(ci.CiError):
        ci._guard(["git", "--force"])


def test_review_pr_refuses_an_option_injection_base(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    with pytest.raises(ci.CiError):
        ci.run_review_pr(root, base="--force", no_model=True, dry_run=True,
                         diff_reader=lambda _root, _pr, _base: "")
    with pytest.raises(ci.CiError):
        ci.run_review_pr(root, base="main\n--force", no_model=True, dry_run=True,
                         diff_reader=lambda _root, _pr, _base: "")


def test_sources_do_not_contain_a_git_push_invocation():
    for path in (Path(ci.__file__), Path(pr_watch.__file__)):
        source = path.read_text(encoding="utf-8")
        assert '["git", "push' not in source, path
        assert "'git', 'push" not in source, path


def test_proposal_ids_cannot_escape_the_state_directory(tmp_path):
    with pytest.raises(ci.CiError):
        ci.write_proposal(tmp_path, "../outside", {"a": 1})
    with pytest.raises(ci.CiError):
        ci.write_proposal(tmp_path, "7", {"a": 1}, proposal_id="../../x")
