"""WP-8403: crash-proof ``CampaignJournal``, self-hosting guard and post-WP
pipeline.

Deterministic, no live network / LLM / git-remote calls. Covers atomic journal
persistence + secret scrubbing, crash/restart resume, 429/500 cooldown, budget
exhaustion, ``CampaignRunner(journal_hook=...)`` integration, the self-hosting
bootstrap guard, the post-WP pipeline (tests / dogfood / bounded CI with mocked
push+poll+fix) and ``HandoffReport`` markdown.
"""

from __future__ import annotations

import json
import shutil
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito.campaign import (
    CampaignRunner,
    WorkPackage,
    approve_plan,
    plan_campaign,
)
from pedacito.campaign_journal import (
    CampaignJournal,
    CampaignJournalError,
    HandoffReport,
    PostCampaignPipeline,
    ProtectedBranchError,
    SelfHostingGuardError,
    check_self_hosting_safety,
    list_campaigns,
    load_campaign_journal,
    make_journal_event_callback,
    make_journal_hook,
    prepare_resume,
)
from pedacito.config import Config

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


def _plan(root: Path, *wp_ids: str, **kw):
    wps = [WorkPackage(wid, target_files=["mod.py"]) for wid in wp_ids]
    return plan_campaign("goal", wps, project_root=root, is_git=False, **kw)


_SECRET = "sk-ant-abcdefghijklmnopqrstuvwxyz"


# --------------------------------------------------------------------------- #
# atomic persistence, listing, scrubbing
# --------------------------------------------------------------------------- #

def test_journal_atomic_persist_and_roundtrip(tmp_path):
    root = _proj(tmp_path)
    plan = _plan(root, "A", "B")
    journal = CampaignJournal(root, plan.campaign_id, plan=plan)
    journal.save()

    path = Path(root) / ".pedacito" / "campaigns" / f"{plan.campaign_id}.json"
    assert path.is_file()

    loaded = load_campaign_journal(root, plan.campaign_id)
    assert loaded.campaign_id == plan.campaign_id
    assert loaded.status == "pending"
    assert loaded.plan is not None
    assert [w.wp_id for w in loaded.plan.work_packages] == ["A", "B"]

    # No torn temp files left behind after the atomic swap.
    assert list(path.parent.glob("*.tmp")) == []


def test_journal_scrubs_secrets_before_disk(tmp_path):
    root = _proj(tmp_path)
    plan = _plan(root, "A")
    journal = CampaignJournal(root, plan.campaign_id, plan=plan)
    journal.record_wp(plan.work_packages[0])
    journal.wp_records["A"]["error"] = f"auth failed with {_SECRET}"
    journal.save()

    raw = (Path(root) / ".pedacito" / "campaigns"
           / f"{plan.campaign_id}.json").read_text(encoding="utf-8")
    assert _SECRET not in raw
    assert "[REDACTED]" in raw


def test_list_campaigns(tmp_path):
    root = _proj(tmp_path)
    p1 = _plan(root, "A")
    p2 = _plan(root, "B")
    CampaignJournal(root, p1.campaign_id, plan=p1, status="running").save()
    CampaignJournal(root, p2.campaign_id, plan=p2, status="completed").save()

    items = list_campaigns(root)
    ids = {item["campaign_id"] for item in items}
    assert p1.campaign_id in ids and p2.campaign_id in ids
    by_id = {item["campaign_id"]: item for item in items}
    assert by_id[p1.campaign_id]["status"] == "running"
    assert by_id[p2.campaign_id]["status"] == "completed"


def test_unsafe_campaign_id_rejected(tmp_path):
    root = _proj(tmp_path)
    with pytest.raises(CampaignJournalError):
        CampaignJournal(root, "../evil")


# --------------------------------------------------------------------------- #
# crash / restart resume
# --------------------------------------------------------------------------- #

def test_prepare_resume_recovers_running_wp_keeps_applied(tmp_path):
    root = _proj(tmp_path)
    plan = _plan(root, "A", "B", "C")
    journal = CampaignJournal(root, plan.campaign_id, plan=plan)
    # A already applied; B left running mid-WP with a green checkpoint; C
    # left running with an in-flight worktree (dirty).
    journal.record_wp(plan.work_packages[0])
    plan.work_packages[0].status = "applied"
    plan.work_packages[0].checkpoint_id = "cp_a"
    journal.record_wp(plan.work_packages[0])

    plan.work_packages[1].status = "running"
    plan.work_packages[1].checkpoint_id = "cp_b"
    journal.record_wp(plan.work_packages[1])

    plan.work_packages[2].status = "running"
    plan.work_packages[2].checkpoint_id = "cp_c"
    plan.work_packages[2].worktree_path = "/tmp/wt"
    journal.record_wp(plan.work_packages[2])

    journal.status = "running"
    journal.save()

    # Simulate a fresh process reading the disk after a crash.
    loaded = load_campaign_journal(root, plan.campaign_id)
    result = prepare_resume(loaded)

    assert result["resumed"] == ["B"]
    assert result["rolled_back"] == ["C"]

    wps = {w.wp_id: w for w in loaded.plan.work_packages}
    assert wps["A"].status == "applied"          # never re-run completed work
    assert wps["A"].checkpoint_id == "cp_a"
    assert wps["B"].status == "pending"          # resumable: keep green checkpoint
    assert wps["B"].checkpoint_id == "cp_b"
    assert wps["C"].status == "pending"          # dirty: rolled back
    assert wps["C"].checkpoint_id is None
    assert wps["C"].worktree_path is None
    assert loaded.status == "pending"

    # The recovery is itself persisted.
    reloaded = load_campaign_journal(root, plan.campaign_id)
    assert {w.wp_id: w.status for w in reloaded.plan.work_packages} == {
        "A": "applied", "B": "pending", "C": "pending"}


def test_cooldown_recording(tmp_path):
    root = _proj(tmp_path)
    plan = _plan(root, "A")
    journal = CampaignJournal(root, plan.campaign_id, plan=plan)
    journal.record_cooldown(30.0, reason="HTTP 429")
    journal.save()

    assert journal.status == "cooldown"
    assert journal.ledger.cooldown_until > time.time()
    assert journal.in_cooldown() is True
    assert journal.ledger.resume_reason == "HTTP 429"

    journal.clear_cooldown(resume_reason="retry")
    assert journal.status == "pending"
    assert journal.in_cooldown() is False


def test_budget_exhaustion_pauses(tmp_path):
    root = _proj(tmp_path)
    plan = _plan(root, "A", max_cost=1.0, max_minutes=5.0)
    journal = CampaignJournal(root, plan.campaign_id, plan=plan)

    # Within budget -> ok.
    assert journal.check_budget().ok is True

    journal.add_cost(1.5)
    check = journal.check_budget()
    assert check.ok is False and check.exceeded is True
    assert journal.status == "paused"
    assert "max_cost" in check.reason

    # Reload and confirm the pause is durable.
    loaded = load_campaign_journal(root, plan.campaign_id)
    assert loaded.status == "paused"

    # A fresh journal tripped on elapsed minutes.
    j2 = CampaignJournal(root, plan.campaign_id + "2", plan=plan)
    j2.add_elapsed(5.0 * 60 + 1)
    check2 = j2.check_budget()
    assert check2.ok is False and "max_minutes" in check2.reason
    assert j2.status == "paused"


# --------------------------------------------------------------------------- #
# CampaignRunner integration
# --------------------------------------------------------------------------- #

def test_campaign_runner_journal_hook_integration(tmp_path):
    root = _proj(tmp_path)
    plan = _plan(root, "A")
    approve_plan(plan)
    journal = CampaignJournal(root, plan.campaign_id, plan=plan)

    def executor(wp, ctx):
        ctx.ws.edit("mod.py", "VALUE = 1", "VALUE = 2")
        return {"ok": True, "summary": "bumped"}

    runner = CampaignRunner(
        plan, cfg=Config(), wp_executor=executor,
        journal_hook=make_journal_hook(journal),
        event_callback=make_journal_event_callback(journal))
    result = runner.run()

    assert result["ok"] is True and result["applied"] == ["A"]
    assert journal.status == "completed"
    assert journal.wp_records["A"]["status"] == "applied"
    assert journal.wp_records["A"]["checkpoint_id"]
    assert journal.wp_records["A"]["finished_at"]

    loaded = load_campaign_journal(root, plan.campaign_id)
    assert loaded.status == "completed"
    assert loaded.wp_records["A"]["status"] == "applied"


def test_campaign_journal_accumulates_token_and_cost_usage(tmp_path):
    """CAMPAIGN-03: a WP's real token/cost usage reaches the journal ledger."""
    root = _proj(tmp_path)
    plan = _plan(root, "A")
    approve_plan(plan)
    journal = CampaignJournal(root, plan.campaign_id, plan=plan)

    def executor(wp, ctx):
        ctx.ws.edit("mod.py", "VALUE = 1", "VALUE = 2")
        return {"ok": True, "summary": "bumped", "tokens_in": 120,
                "tokens_out": 45, "cached_tokens": 30, "cost_usd": 0.0125}

    runner = CampaignRunner(
        plan, cfg=Config(), wp_executor=executor,
        journal_hook=make_journal_hook(journal))
    result = runner.run()

    assert result["ok"] is True and result["applied"] == ["A"]
    assert journal.ledger.tokens_in == 120
    assert journal.ledger.tokens_out == 45
    assert journal.ledger.cached_tokens == 30
    assert journal.ledger.cost_usd == pytest.approx(0.0125)

    loaded = load_campaign_journal(root, plan.campaign_id)
    assert loaded.ledger.tokens_in == 120
    assert loaded.ledger.tokens_out == 45
    assert loaded.ledger.cached_tokens == 30
    assert loaded.ledger.cost_usd == pytest.approx(0.0125)

    report = PostCampaignPipeline(test_command="true",
                                  test_runner=lambda cmd, r: {"ok": True,
                                                              "command": cmd})
    handoff = report.run(journal)
    assert handoff.ledger["tokens_in"] == 120
    assert handoff.ledger["tokens_out"] == 45


# --------------------------------------------------------------------------- #
# self-hosting bootstrap guard
# --------------------------------------------------------------------------- #

def _self_repo(tmp_path: Path) -> Path:
    root = tmp_path / "pedacito-src"
    (root / "pedacito").mkdir(parents=True)
    (root / "pedacito" / "__init__.py").write_text("", encoding="utf-8")
    (root / "pyproject.toml").write_text(
        '[project]\nname = "pedacito"\n', encoding="utf-8")
    return root


def test_self_hosting_blocks_editable_in_place(tmp_path, monkeypatch):
    root = _self_repo(tmp_path)
    monkeypatch.setattr(
        "pedacito.campaign_journal._active_package_dir",
        lambda: str(root / "pedacito"))
    with pytest.raises(SelfHostingGuardError):
        check_self_hosting_safety(root)
    # Explicit opt-out allows it.
    result = check_self_hosting_safety(root, allow_unsafe_self_edit=True)
    assert result.is_editable_in_place is True
    assert result.safe is True


def test_self_hosting_allows_isolated_package(tmp_path, monkeypatch):
    root = _self_repo(tmp_path)
    external = tmp_path / "venv" / "site-packages" / "pedacito"
    external.mkdir(parents=True)
    monkeypatch.setattr(
        "pedacito.campaign_journal._active_package_dir", lambda: str(external))
    result = check_self_hosting_safety(root)
    assert result.is_self_target is True
    assert result.is_editable_in_place is False
    assert result.safe is True


def test_self_hosting_allows_non_pedacito_target(tmp_path, monkeypatch):
    root = _proj(tmp_path, "other")
    external = tmp_path / "venv" / "site-packages" / "pedacito"
    external.mkdir(parents=True)
    monkeypatch.setattr(
        "pedacito.campaign_journal._active_package_dir", lambda: str(external))
    result = check_self_hosting_safety(root)
    assert result.is_self_target is False
    assert result.is_editable_in_place is False
    assert result.safe is True


# --------------------------------------------------------------------------- #
# post-WP pipeline + handoff report
# --------------------------------------------------------------------------- #

def test_pipeline_test_and_dogfood_stages(tmp_path):
    root = _proj(tmp_path)
    plan = _plan(root, "A")
    journal = CampaignJournal(root, plan.campaign_id, plan=plan)

    pipeline = PostCampaignPipeline(
        test_command="pytest -q",
        dogfood_command="scripts/dogfood.sh",
        test_runner=lambda cmd, root: {"ok": True, "command": cmd},
        dogfood_runner=lambda cmd, root: {"ok": False, "command": cmd,
                                          "error": "broken"},
        fixer=lambda *a, **kw: {"ok": True, "command": "fix applied"},
        max_fix_retries=2,
    )
    report = pipeline.run(journal)

    assert report.test_results[0]["ok"] is True
    assert len(report.dogfood_results) == 2       # first fail + one bounded fix
    assert report.dogfood_results[1]["ok"] is True
    assert report.auto_merged_to_main is False


def test_pipeline_ci_push_poll_and_fix(tmp_path):
    root = _proj(tmp_path)
    plan = _plan(root, "A")
    journal = CampaignJournal(root, plan.campaign_id, plan=plan)
    journal.wp_records["A"]["status"] = "applied"

    pushed: list[str] = []
    polls = iter([
        {"checks": [{"name": "lint", "state": "failure"}],
         "url": "https://ci.example/run/1"},
        {"checks": [], "url": "https://ci.example/run/2"},
    ])

    pipeline = PostCampaignPipeline(
        push=True, dev_branch="feature/x",
        test_runner=lambda cmd, root: {"ok": True, "command": cmd},
        git_push=lambda branch, root: pushed.append(branch),
        poller=lambda root, branch: next(polls),
        fixer=lambda root, branch, failures: {"ok": True},
        max_ci_cycles=3, max_fix_retries=2,
    )
    report = pipeline.run(journal)

    assert pushed == ["feature/x"]
    assert report.commits == ["feature/x"]
    assert report.auto_merged_to_main is False
    assert report.ci_results[0]["ok"] is True
    assert report.ci_links == ["https://ci.example/run/2"]


def test_pipeline_refuses_push_to_main(tmp_path):
    root = _proj(tmp_path)
    plan = _plan(root, "A")
    journal = CampaignJournal(root, plan.campaign_id, plan=plan)

    for branch in ("main", "master", "MAIN"):
        pipeline = PostCampaignPipeline(
            push=True, dev_branch=branch,
            test_runner=lambda cmd, root: {"ok": True, "command": cmd},
            git_push=lambda branch, root: None)
        with pytest.raises(ProtectedBranchError):
            pipeline.run(journal)


def test_handoff_report_markdown_completeness(tmp_path):
    root = _proj(tmp_path)
    plan = _plan(root, "A")
    journal = CampaignJournal(root, plan.campaign_id, plan=plan)
    journal.record_wp(plan.work_packages[0])
    journal.wp_records["A"]["status"] = "applied"
    journal.wp_records["A"]["checkpoint_id"] = "cp_1"
    journal.add_tokens(10, 20, cached_tokens=5)
    journal.add_cost(0.1234)

    report = HandoffReport(
        campaign_id=plan.campaign_id,
        branch="feature/x", is_git=True,
        checkpoints=["cp_1"], commits=["feature/x"],
        wp_statuses={"A": "applied"},
        test_results=[{"ok": True, "command": "pytest -q"}],
        ci_results=[{"ok": True, "cycle": 1, "checks": []}],
        ci_links=["https://ci.example/run/1"],
        ledger=journal.ledger.to_dict(),
        caveats=["manual merge required"],
    )
    md = report.to_markdown()
    assert plan.campaign_id in md
    assert "Auto-merged to main/master:" in md
    assert "NO (always False)" in md
    assert "Manual review required" in md
    assert "never" in md
    assert "Checkpoints" in md
    assert "Work-package status" in md
    assert "| `A` | applied |" in md
    assert "Token / cost / cache ledger" in md
    assert "tokens_in: 10" in md
    assert "https://ci.example/run/1" in md
    assert "manual merge required" in md

    # to_dict is JSON-safe and always reports auto_merged_to_main False.
    d = report.to_dict()
    json.dumps(d)
    assert d["auto_merged_to_main"] is False


# --------------------------------------------------------------------------- #
# protected-branch refspec normalization
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize(
    "ref",
    [
        "",
        "   ",
        "main",
        "master",
        "refs/heads/main",
        "origin/main",
        "refs/remotes/origin/main",
        "HEAD:main",
        "main:main",
        "+feature:refs/heads/main",
        "feature:refs/heads/master",
    ],
)
def test_assert_not_protected_rejects(ref):
    with pytest.raises(ProtectedBranchError):
        PostCampaignPipeline._assert_not_protected(ref)


@pytest.mark.parametrize("ref", ["v0.8.4-dev", "feature/x", "dev"])
def test_assert_not_protected_allows_dev(ref):
    PostCampaignPipeline._assert_not_protected(ref)


# --------------------------------------------------------------------------- #
# plan-less resume
# --------------------------------------------------------------------------- #

def _rec(status: str, **overrides) -> dict:
    rec = {
        "wp_id": "", "status": status, "checkpoint_id": None, "ratchet_id": None,
        "session_branch_id": None, "worktree_path": None, "worktree_branch": None,
        "failed_candidate_ref": None, "repair_attempts": 0, "escalated": False,
        "started_at": None, "finished_at": None, "error": None,
    }
    rec.update(overrides)
    return rec


def test_prepare_resume_planless_wp_records(tmp_path):
    root = _proj(tmp_path)
    cid = "camp_planless"
    journal = CampaignJournal(root, cid, plan=None, wp_records={
        "A": _rec("running", wp_id="A", checkpoint_id="cp_a"),
        "B": _rec("running", wp_id="B", worktree_path="/tmp/wt"),
        "C": _rec("applied", wp_id="C"),
    })
    journal.status = "running"
    journal.save()

    loaded = load_campaign_journal(root, cid)
    assert loaded.plan is None

    result = prepare_resume(loaded)

    assert result["resumed"] == ["A"]
    assert result["rolled_back"] == ["B"]
    assert loaded.wp_records["A"]["status"] == "pending"
    assert loaded.wp_records["A"]["checkpoint_id"] == "cp_a"
    assert loaded.wp_records["B"]["status"] == "pending"
    assert loaded.wp_records["B"]["worktree_path"] is None
    assert loaded.wp_records["B"]["checkpoint_id"] is None
    assert loaded.wp_records["C"]["status"] == "applied"   # never re-run
    assert loaded.status == "pending"


# --------------------------------------------------------------------------- #
# CLI-11: monotonic WP timestamps
# --------------------------------------------------------------------------- #

def test_record_wp_clamps_finished_at_to_started_at(tmp_path):
    root = _proj(tmp_path)
    plan = _plan(root, "A")
    journal = CampaignJournal(root, plan.campaign_id, plan=plan)
    wp = plan.work_packages[0]
    # A future started_at (clock skew / out-of-order events) must never let the
    # finished_at fall earlier than it.
    journal.wp_records["A"]["started_at"] = "2999-01-01T00:00:00Z"
    wp.status = "applied"
    journal.record_wp(wp)

    rec = journal.wp_records["A"]
    assert rec["finished_at"] >= rec["started_at"]
    assert rec["finished_at"] == "2999-01-01T00:00:00Z"


# --------------------------------------------------------------------------- #
# CAM-07: handoff report resolves the real checked-out git branch
# --------------------------------------------------------------------------- #

def test_current_git_branch_resolves_and_detaches(tmp_path):
    import subprocess
    from pedacito.campaign_journal import current_git_branch

    root = tmp_path / "repo"
    root.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.email", "a@b.c"], cwd=root,
                   check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=root, check=True)
    (root / "f.txt").write_text("x\n", encoding="utf-8")
    subprocess.run(["git", "add", "f.txt"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=root, check=True)
    subprocess.run(["git", "checkout", "-qb", "feature/qa"], cwd=root,
                   check=True)

    assert current_git_branch(root) == "feature/qa"
    # A non-git directory resolves to "" (never "(none / non-git)" from a repo).
    nongit = tmp_path / "nongit"
    nongit.mkdir()
    assert current_git_branch(nongit) == ""


@gitmark
def test_pipeline_run_resolves_git_branch_in_handoff_report(tmp_path):
    import subprocess
    from pedacito.campaign_journal import current_git_branch

    root = tmp_path / "repo"
    root.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.email", "a@b.c"], cwd=root,
                   check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=root, check=True)
    (root / "f.txt").write_text("x\n", encoding="utf-8")
    subprocess.run(["git", "add", "f.txt"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=root, check=True)
    subprocess.run(["git", "checkout", "-qb", "feature/qa"], cwd=root,
                   check=True)

    plan = plan_campaign("g", [WorkPackage("A", target_files=["f.txt"])],
                         project_root=root, is_git=True)
    journal = CampaignJournal(root, plan.campaign_id, plan=plan)
    report = PostCampaignPipeline(
        test_command="true",
        test_runner=lambda cmd, r: {"ok": True, "command": cmd}).run(journal)
    assert report.is_git is True
    assert report.branch == current_git_branch(root) == "feature/qa"
    markdown = report.to_markdown()
    assert "feature/qa" in markdown
    assert "(none / non-git)" not in markdown
