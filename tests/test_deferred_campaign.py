"""Deferred Polish Work Package D-03 regressions (v0.8.6).

Deterministic and offline. Covers the two deferred polish items:

* C4-M6 -- a freeform (spec-less) ``pdc campaign plan`` goal that clearly lists
  several deliverables (semicolon-separated clauses, or one prose sentence
  naming distinct file targets) decomposes into a clean multi-WP DAG with
  inferred dependencies, while a single simple clause stays one WP.
* C5-L1 -- after a worktree WP branch has been cleanly merged into the campaign
  branch and its worktree removed, the temporary ``pedacito/campaign-WP-*``
  branch is deleted with a safe ``git branch -d`` (best effort), preserving
  rollback checkpoints.
"""
from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito.campaign import (  # noqa: E402
    CampaignRunner,
    WorkPackage,
    approve_plan,
    plan_campaign,
    topological_order,
)
from pedacito.config import Config  # noqa: E402

_HAS_GIT = shutil.which("git") is not None
gitmark = pytest.mark.skipif(not _HAS_GIT, reason="git is not installed")


def _git(root: Path, *args: str) -> str:
    p = subprocess.run(["git", *args], cwd=str(root), check=False,
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace")
    return (p.stdout or "") + (p.stderr or "")


def _git_repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.email", "a@b.c"], cwd=root,
                   check=True)
    subprocess.run(["git", "config", "user.name", "test"], cwd=root,
                   check=True)
    subprocess.run(["git", "branch", "-M", "feature"], cwd=root, check=True)
    (root / "mod.py").write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "mod.py"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=root, check=True)
    return root


# --------------------------------------------------------------------------- #
# C4-M6: freeform multi-deliverable decomposition
# --------------------------------------------------------------------------- #

def test_freeform_semicolon_goal_decomposes(tmp_path):
    goal = "Add HUD turn counter; add persistence unit tests; update README.md"
    plan = plan_campaign(goal, [], project_root=tmp_path, is_git=False)
    assert [w.wp_id for w in plan.work_packages] == ["WP-1", "WP-2", "WP-3"]
    by_id = {w.wp_id: w for w in plan.work_packages}
    # Each deliverable is a concise clause, never the raw goal in one title.
    assert by_id["WP-1"].title == "Add HUD turn counter"
    assert by_id["WP-2"].title == "add persistence unit tests"
    assert by_id["WP-3"].title == "update README.md"
    # File targets are extracted so dependency inference has something to use.
    assert by_id["WP-3"].target_files == ["README.md"]
    assert by_id["WP-1"].target_files == []
    assert "spec_hint" in plan.metadata


def test_freeform_monolithic_semicolon_wp_decomposes(tmp_path):
    """The CLI/cockpit monolithic ``{"wp_id": "WP-1", "title": goal}`` for a
    semicolon-separated spec-less goal is decomposed too."""
    goal = "Add HUD turn counter; add persistence unit tests; update README.md"
    plan = plan_campaign(goal, [{"wp_id": "WP-1", "title": goal}],
                         project_root=tmp_path, is_git=False)
    assert [w.wp_id for w in plan.work_packages] == ["WP-1", "WP-2", "WP-3"]


def test_freeform_sentence_distinct_files_infers_dependency(tmp_path):
    """A single sentence naming distinct file targets splits, and the test
    package depends on the source package it tests (B5 inference)."""
    goal = ("Add retries to src/client.py, add unit tests to "
            "tests/test_client.py, and update README.md")
    plan = plan_campaign(goal, [], project_root=tmp_path, is_git=False)
    by_id = {w.wp_id: w for w in plan.work_packages}
    assert set(by_id) == {"WP-1", "WP-2", "WP-3"}
    assert by_id["WP-1"].target_files == ["src/client.py"]
    assert by_id["WP-2"].target_files == ["tests/test_client.py"]
    assert by_id["WP-3"].target_files == ["README.md"]
    # tests/test_client.py tests src/client.py -> WP-2 depends on WP-1.
    assert "WP-1" in by_id["WP-2"].dependencies
    topological_order(plan.work_packages)


def test_freeform_single_clause_stays_one_wp(tmp_path):
    plan = plan_campaign("Add a HUD turn counter", [],
                         project_root=tmp_path, is_git=False)
    assert len(plan.work_packages) == 1
    assert plan.work_packages[0].wp_id == "WP-1"


def test_freeform_single_deliverable_with_semicolon_stays_one(tmp_path):
    """A semicolon inside a single deliverable (not a list of deliverables) must
    not over-split into multiple packages."""
    goal = ("Refactor the client to use async; the retries should be "
            "exponential.")
    plan = plan_campaign(goal, [], project_root=tmp_path, is_git=False)
    assert len(plan.work_packages) == 1


def test_freeform_sentence_without_distinct_files_stays_one(tmp_path):
    """A prose goal with no file targets is a single package, even with 'and'."""
    goal = "Refactor the codebase to use async everywhere and remove sync wrappers."
    plan = plan_campaign(goal, [], project_root=tmp_path, is_git=False)
    assert len(plan.work_packages) == 1


# --------------------------------------------------------------------------- #
# C5-L1: temporary WP branch cleanup after a clean merge
# --------------------------------------------------------------------------- #

@gitmark
def test_clean_merge_deletes_campaign_wp_branch(tmp_path):
    root = _git_repo(tmp_path)
    plan = plan_campaign(
        "g",
        [WorkPackage("A", target_files=["a.txt"])],
        project_root=root, is_git=True, use_worktrees=True)
    approve_plan(plan)

    def executor(wp, ctx):
        ctx.ws.write(wp.target_files[0], "content\n")
        return {"ok": True, "summary": "A"}

    runner = CampaignRunner(plan, cfg=Config(), wp_executor=executor)
    result = runner.run()
    assert result["ok"] is True
    wp = plan.work_packages[0]
    assert wp.worktree_branch
    assert wp.worktree_branch.startswith("pedacito/campaign-")
    # The temporary WP branch is gone after the clean merge + worktree removal.
    assert _git(root, "branch", "--list", wp.worktree_branch).strip() == ""
    # The worktree directory was removed and the change landed in the root.
    assert wp.worktree_path is None
    assert (root / "a.txt").read_text(encoding="utf-8") == "content\n"


@gitmark
def test_failed_wp_preserves_branch_for_rollback(tmp_path):
    """A WP that fails before merging must keep its branch for inspection."""
    root = _git_repo(tmp_path)
    plan = plan_campaign(
        "g",
        [WorkPackage("A", target_files=["a.txt"])],
        project_root=root, is_git=True, use_worktrees=True)
    approve_plan(plan)

    def executor(wp, ctx):
        ctx.ws.write("a.txt", "partial\n")
        raise RuntimeError("boom")

    runner = CampaignRunner(plan, cfg=Config(), wp_executor=executor)
    result = runner.run()
    assert result["failed"] == ["A"]
    wp = plan.work_packages[0]
    assert wp.worktree_branch
    # The branch is still there (never merged, safe delete must not touch it).
    assert _git(root, "branch", "--list", wp.worktree_branch).strip() != ""
