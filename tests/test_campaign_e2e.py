"""WP-8405 Track A: end-to-end Campaign Mode smoke tests (git + non-git).

Fast, deterministic integration coverage over the whole v0.8.4 campaign stack:
``campaign`` (planner/runner), ``campaign_gates`` (tiered gates + repair
escalation), ``campaign_journal`` (durable journal, self-hosting guard,
handoff report), ``campaign_cockpit`` (pause/takeover/resume) and
``channels`` (scrubbed operator alerts), plus the ``cli/cmd_campaign`` resume
and handoff helpers.

No live LLM, network or git remote is touched: gate calls, channel transport
and repair profiles are injected fakes. Real temporary git repos are created
only for the worktree isolation path.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import campaign_journal, channels
from pedacito.campaign import (
    CampaignApprovalRequiredError,
    CampaignError,
    CampaignRunner,
    WorkPackage,
    approve_plan,
    plan_campaign,
    topological_order,
)
from pedacito.campaign_cockpit import (
    pause_campaign,
    resume_campaign,
    takeover_campaign,
)
from pedacito.campaign_gates import (
    HostedRoutingBlockedError,
    ProfilePolicyEnforcer,
    RepairEscalationController,
    ReviewPacket,
    TieredGateEvaluator,
    classify_tier,
    make_gate_hook,
)
from pedacito.campaign_journal import (
    CampaignJournal,
    SelfHostingGuardError,
    check_self_hosting_safety,
    load_campaign_journal,
    make_journal_event_callback,
    make_journal_hook,
    prepare_resume,
)
from pedacito.channels import RelayChannel, notify_campaign_event
from pedacito.cli.cmd_campaign import (
    _campaign_handoff_report,
    _campaign_resume_pending,
)
from pedacito.config import Config
from pedacito.index import Index

_HAS_GIT = shutil.which("git") is not None
gitmark = pytest.mark.skipif(not _HAS_GIT, reason="git is not installed")

_SECRET = "AKIAIOSFODNN7EXAMPLE"


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #

def _proj(tmp_path: Path, name: str = "proj") -> Path:
    root = tmp_path / name
    root.mkdir()
    (root / "core.py").write_text("VALUE = 1\n", encoding="utf-8")
    (root / "docs.md").write_text("# docs\n", encoding="utf-8")
    return root


def _git(root: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args], cwd=str(root), check=False, capture_output=True,
        text=True, encoding="utf-8", errors="replace")
    return (proc.stdout or "") + (proc.stderr or "")


def _git_repo(tmp_path: Path, *, dev_branch: str = "v0.8.4-dev") -> Path:
    """A real repo whose base commit lives on ``main`` (optionally checked out
    onto ``dev_branch``), so a campaign can be tested against a dev branch."""
    root = tmp_path / "repo"
    root.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.email", "a@b.c"], cwd=root,
                   check=True)
    subprocess.run(["git", "config", "user.name", "test"], cwd=root,
                   check=True)
    (root / "README.md").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-qm", "base"], cwd=root, check=True)
    subprocess.run(["git", "branch", "-M", "main"], cwd=root, check=True)
    if dev_branch:
        subprocess.run(["git", "checkout", "-qb", dev_branch], cwd=root,
                       check=True)
    return root


def _valid_content(rel: str, wp_id: str) -> str:
    """Valid, non-placeholder content for the edit engine's syntax guards."""
    lower = rel.lower()
    if lower.endswith(".py"):
        return f'VALUE = "{wp_id}"\n'
    if lower.endswith((".js", ".jsx", ".ts", ".tsx")):
        return f'export const value = "{wp_id}";\n'
    return f"{wp_id} updated\n"


def _cfg_with_desk() -> Config:
    cfg = Config()
    cfg.permission_relay_channels = [
        {"name": "desk", "kind": "ntfy", "url": "https://ntfy.sh/topic"},
    ]
    return cfg


def _gate_caller(calls: list) -> object:
    def caller(messages, max_tokens, schema, tools):
        calls.append({"messages": messages, "tools": tools,
                      "max_tokens": max_tokens, "schema": schema})
        return json.dumps({
            "verdict": "approved",
            "reasons": ["diff and verification agree"],
            "risk_level": "low",
        })

    return caller


class _StaticPacketBuilder:
    """A minimal ReviewPacket builder so gate tests never touch git/lsp."""

    def __init__(self) -> None:
        self.tiers: list[str] = []

    def build(self, *, checkpoint_id: str = "", tier: str = "tier2",
              **_kwargs) -> ReviewPacket:
        self.tiers.append(tier)
        return ReviewPacket(
            wp_id="", tier=tier, changed_files=["core.py"],
            checkpoint_diff="--- a/core.py\n+++ b/core.py\n")


class RecordingBlackboard:
    """A duck-typed blackboard that records advisory file locks + findings."""

    def __init__(self) -> None:
        self.acquired: list[str] = []
        self.released: list[str] = []
        self.published: list[tuple[str, dict]] = []

    def acquire_lock(self, scope, rel, sid, **_kwargs):
        self.acquired.append(rel)
        return True, None

    def release_lock(self, scope, rel, sid):
        self.released.append(rel)
        return True

    def publish(self, scope, topic, sid, data):
        self.published.append((topic, dict(data)))


# --------------------------------------------------------------------------- #
# 1. non-git multi-WP campaign end to end
# --------------------------------------------------------------------------- #

def test_non_git_multi_wp_campaign_e2e(tmp_path):
    root = _proj(tmp_path)
    index = Index(root, [])
    plan = plan_campaign(
        "ship the non-git campaign",
        [
            WorkPackage("WP-1", title="Security hardening",
                        target_files=["core.py"]),
            WorkPackage("WP-2", title="Document the API",
                        target_files=["docs.md"], dependencies=["WP-1"]),
            WorkPackage("WP-3", title="GUI panel",
                        target_files=["gui/panel.jsx"]),
            WorkPackage("WP-4", title="GUI dialog",
                        target_files=["gui/dialog.tsx"]),
        ],
        project_root=root, index=index, is_git=False, use_worktrees=False,
    )
    assert plan.approved is False
    # The two GUI packages are serialised through the shared `gui` mutex lock.
    assert plan.mutex_locks.get("gui") == ["WP-3", "WP-4"]
    order = topological_order(plan.work_packages)
    assert order.index("WP-1") < order.index("WP-2")
    by_id = {wp.wp_id: wp for wp in plan.work_packages}
    assert classify_tier(by_id["WP-1"]) == "tier1"    # security keyword
    assert classify_tier(by_id["WP-2"]) == "tier2"

    journal = CampaignJournal(root, plan.campaign_id, plan=plan)
    blackboard = RecordingBlackboard()
    executed: list[str] = []
    handoffs: list[list[str]] = []

    def executor(wp, ctx):
        executed.append(wp.wp_id)
        if wp.wp_id == "WP-2":
            handoffs.append([h.wp_id for h in ctx.handoffs])
        ctx.ws.write(f"generated/{wp.wp_id}.py",
                     f'GENERATED = "{wp.wp_id}"\n')
        ctx.ws.write(wp.target_files[0],
                     _valid_content(wp.target_files[0], wp.wp_id))
        return {"ok": True, "summary": f"{wp.wp_id} applied"}

    calls: list = []
    packet_builder = _StaticPacketBuilder()
    evaluator = TieredGateEvaluator(llm_caller=_gate_caller(calls))
    gate_hook = make_gate_hook(evaluator, packet_builder=packet_builder)

    runner = CampaignRunner(
        plan, cfg=Config(), index=index, wp_executor=executor,
        gate_hook=gate_hook, blackboard=blackboard,
        journal_hook=make_journal_hook(journal),
        event_callback=make_journal_event_callback(journal),
        max_parallel=4,
    )

    # Plan-first approval: nothing on disk is touched before approve_plan().
    before = {p: (root / p).read_text(encoding="utf-8")
              for p in ("core.py", "docs.md")}
    with pytest.raises(CampaignApprovalRequiredError):
        runner.run()
    assert {p: (root / p).read_text(encoding="utf-8") for p in before} == before
    assert not (root / ".pedacito").exists()
    assert "generated/WP-1.py" not in index.files

    approve_plan(plan)
    result = runner.run()

    assert result["ok"] is True
    assert result["applied"] == ["WP-1", "WP-2", "WP-3", "WP-4"]
    assert executed == ["WP-1", "WP-2", "WP-3", "WP-4"]
    assert handoffs == [["WP-1"]]                   # dependency handoff carried
    # Advisory mutex locks were acquired and released for every target file.
    for wp in plan.work_packages:
        assert wp.target_files[0] in blackboard.acquired
        assert wp.target_files[0] in blackboard.released

    # Single-turn Tier 1 / Tier 2 sign-off, never a tool loop.
    assert evaluator.turns == 4
    assert len(calls) == 4
    assert all(call["tools"] == () for call in calls)
    assert set(packet_builder.tiers) == {"tier1", "tier2"}
    for wp in plan.work_packages:
        assert wp.micro_facts["gate_decision"]["verdict"] == "approved"

    # Incremental reindex picked up every generated file.
    for wp in plan.work_packages:
        assert (root / f"generated/{wp.wp_id}.py").is_file()
        assert f"generated/{wp.wp_id}.py" in index.files
        assert (root / wp.target_files[0]).read_text(
            encoding="utf-8") == _valid_content(
                wp.target_files[0], wp.wp_id)

    # Durable journal + handoff report, with no git repository involved.
    assert journal.status == "completed"
    reloaded = load_campaign_journal(root, plan.campaign_id)
    assert reloaded.status == "completed"
    assert all(rec["status"] == "applied"
               for rec in reloaded.wp_records.values())

    report = _campaign_handoff_report(reloaded)
    assert report.campaign_id == plan.campaign_id
    assert report.is_git is False and report.branch == ""
    assert report.to_dict()["auto_merged_to_main"] is False
    assert set(report.wp_statuses.values()) == {"applied"}
    assert len(report.checkpoints) == 4
    markdown = report.to_markdown()
    assert plan.campaign_id in markdown
    assert "Auto-merged to main/master" in markdown
    assert "never" in markdown.lower()


# --------------------------------------------------------------------------- #
# 2. git multi-WP parallel worktree campaign end to end
# --------------------------------------------------------------------------- #

@gitmark
def test_git_parallel_worktree_campaign_e2e(tmp_path):
    root = _git_repo(tmp_path)
    before_main = _git(root, "rev-parse", "main").strip()
    assert before_main
    assert _git(root, "symbolic-ref", "--short", "HEAD").strip() == \
        "v0.8.4-dev"

    plan = plan_campaign(
        "parallel worktree campaign",
        [
            WorkPackage("WP-A", target_files=["a.txt"]),
            WorkPackage("WP-B", target_files=["b.txt"]),
            WorkPackage("WP-G1", target_files=["gui/panel.jsx"]),
            WorkPackage("WP-G2", target_files=["gui/dialog.tsx"]),
        ],
        project_root=root, is_git=True, use_worktrees=True,
    )
    assert plan.mutex_locks.get("gui") == ["WP-G1", "WP-G2"]
    approve_plan(plan)

    lock = threading.Lock()
    state = {"active": 0, "max": 0, "gui_active": 0, "gui_max": 0}

    def executor(wp, ctx):
        is_gui = wp.wp_id.startswith("WP-G")
        with lock:
            state["active"] += 1
            state["max"] = max(state["max"], state["active"])
            if is_gui:
                state["gui_active"] += 1
                state["gui_max"] = max(state["gui_max"], state["gui_active"])
        try:
            time.sleep(0.2)
            ctx.ws.write(wp.target_files[0],
                         _valid_content(wp.target_files[0], wp.wp_id))
            return {"ok": True, "summary": wp.wp_id}
        finally:
            with lock:
                state["active"] -= 1
                if is_gui:
                    state["gui_active"] -= 1

    runner = CampaignRunner(plan, cfg=Config(), wp_executor=executor,
                            max_parallel=4)
    result = runner.run()

    assert result["ok"] is True
    assert set(result["applied"]) == {"WP-A", "WP-B", "WP-G1", "WP-G2"}
    assert state["max"] >= 2        # non-conflicting WPs ran in parallel
    assert state["gui_max"] == 1    # GUI mutex kept the two GUI WPs serial

    worktrees = [wp for wp in plan.work_packages]
    assert all(wp.status == "applied" for wp in worktrees)
    assert all(wp.worktree_branch for wp in worktrees)
    assert all(wp.worktree_path is None for wp in worktrees)  # cleaned up
    assert len({wp.worktree_branch for wp in worktrees}) == 4

    for target in ("a.txt", "b.txt", "gui/panel.jsx", "gui/dialog.tsx"):
        assert (root / target).is_file()
    assert _git(root, "symbolic-ref", "--short", "HEAD").strip() == \
        "v0.8.4-dev"
    log = _git(root, "log", "--oneline")
    for wid in ("WP-A", "WP-B", "WP-G1", "WP-G2"):
        assert f"campaign: merge {wid}" in log

    # main is never touched: same ref, no campaign files, no stray worktrees.
    assert _git(root, "rev-parse", "main").strip() == before_main
    main_tree = _git(root, "ls-tree", "-r", "--name-only", "main")
    for target in ("a.txt", "b.txt", "gui/panel.jsx", "gui/dialog.tsx"):
        assert target not in main_tree
    assert "campaign-" not in _git(root, "worktree", "list")


@gitmark
def test_parallel_worktree_campaign_merge_race_regression(tmp_path, monkeypatch):
    """A parallel WP's in-flight root merge must never fail another WP's
    worktree creation with a spurious dirty-tree refusal.

    A ``git merge`` into the project root transiently dirties the working
    tree (merged files show as staged until the merge commit lands). Worktree
    creation refuses a dirty tree, so the campaign runner must serialize
    creation against its own merges. This test forces the interleaving
    deterministically: the first merge is applied with ``--no-commit`` and
    held (the tree stays dirty exactly like a slow in-flight merge), while
    the second WP's ratchet snapshot is gated until that merge is in flight,
    so its worktree creation lands inside the merge window. Without merge-lock
    serialization around creation the second WP observes the mid-merge dirty
    tree and the campaign fails; with the fix it waits for the merge and the
    campaign completes.
    """
    from pedacito import campaign as campaign_mod
    from pedacito import ratchet as ratchet_mod

    root = _git_repo(tmp_path)
    plan = plan_campaign(
        "merge race regression",
        [WorkPackage("WP-R1", target_files=["r1.txt"]),
         WorkPackage("WP-R2", target_files=["r2.txt"])],
        project_root=root, is_git=True, use_worktrees=True)
    approve_plan(plan)

    merge_started = threading.Event()
    release_merge = threading.Event()
    gate = threading.Lock()
    gate_state = {"first_done": False}

    real_run_git = campaign_mod._run_git

    def slow_merge(root_, *args, **kw):
        # Emulate a slow merge under load: apply it without committing (the
        # tree stays dirty, exactly like a real in-flight merge), hold briefly,
        # then complete the merge commit.
        if args and args[0] == "merge":
            branch = args[2]
            msg = args[4] if len(args) > 4 and args[3] == "-m" \
                else "campaign merge"
            real_run_git(root_, "merge", "--no-ff", "--no-commit", branch)
            merge_started.set()
            release_merge.wait(timeout=30)
            return real_run_git(root_, "commit", "--no-edit", "-m", msg)
        return real_run_git(root_, *args, **kw)

    monkeypatch.setattr(campaign_mod, "_run_git", slow_merge)

    real_begin = ratchet_mod.begin

    def gated_begin(root_, step, task="", **kw):
        with gate:
            if not gate_state["first_done"]:
                gate_state["first_done"] = True
                return real_begin(root_, step, task=task, **kw)
        # The second WP must not proceed until the first WP's merge is in
        # flight, so its worktree creation lands inside the merge window.
        assert merge_started.wait(timeout=60), "first merge never started"
        return real_begin(root_, step, task=task, **kw)

    monkeypatch.setattr(ratchet_mod, "begin", gated_begin)

    def executor(wp, ctx):
        time.sleep(0.05)
        ctx.ws.write(wp.target_files[0], f"VALUE = '{wp.wp_id}'\n")
        return {"ok": True, "summary": wp.wp_id}

    runner = CampaignRunner(plan, cfg=Config(), wp_executor=executor,
                            max_parallel=2)
    box: dict = {}

    def _run():
        try:
            box["result"] = runner.run()
        except BaseException as exc:  # noqa: BLE001 - surfaced in the assert
            box["error"] = exc

    t = threading.Thread(target=_run, name="race-regression-runner")
    t.start()
    try:
        assert merge_started.wait(timeout=60), "campaign never reached a merge"
        # Give the second WP time to reach its worktree creation: it either
        # waits for the merge lock (fixed) or fails on the dirty tree.
        time.sleep(0.5)
    finally:
        release_merge.set()
        t.join(timeout=120)

    assert not t.is_alive(), "campaign runner did not finish"
    assert "error" not in box, f"campaign raised: {box.get('error')!r}"
    result = box["result"]
    assert result["ok"] is True
    assert set(result["applied"]) == {"WP-R1", "WP-R2"}
    for target in ("r1.txt", "r2.txt"):
        assert (root / target).is_file()
    log = _git(root, "log", "--oneline")
    for wid in ("WP-R1", "WP-R2"):
        assert f"campaign: merge {wid}" in log


@gitmark
def test_git_campaign_on_main_refuses_auto_merge(tmp_path):
    root = _git_repo(tmp_path, dev_branch="")      # stays on `main`
    assert _git(root, "symbolic-ref", "--short", "HEAD").strip() == "main"
    before_main = _git(root, "rev-parse", "main").strip()
    plan = plan_campaign(
        "must not auto-merge",
        [WorkPackage("WP-A", target_files=["a.txt"])],
        project_root=root, is_git=True, use_worktrees=True)
    approve_plan(plan)

    def executor(wp, ctx):
        ctx.ws.write("a.txt", "content\n")
        return {"ok": True}

    runner = CampaignRunner(plan, cfg=Config(), wp_executor=executor)
    with pytest.raises(CampaignError, match="protected branch"):
        runner.run()

    assert _git(root, "rev-parse", "main").strip() == before_main
    assert not (root / "a.txt").exists()
    assert "a.txt" not in _git(root, "ls-tree", "-r", "--name-only", "main")
    worktree_dir = root / ".pedacito" / "worktrees"
    assert not worktree_dir.exists() or not any(worktree_dir.iterdir())


# --------------------------------------------------------------------------- #
# 3. checkpoint / ratchet rollback + escalation cap end to end
# --------------------------------------------------------------------------- #

def test_repair_escalation_rollback_and_channel_alert_e2e(
        tmp_path, monkeypatch):
    from pedacito import checkpoints, ratchet

    root = _proj(tmp_path)
    cfg = _cfg_with_desk()
    checkpoint = checkpoints.create_checkpoint(
        root, "before-WP-1", mode="task", require_complete=True)
    ratchet.begin(root, 1, task="WP-1")

    wp = WorkPackage(
        "WP-1", target_files=["core.py"], profile_tier="worker_fast",
        checkpoint_id=checkpoint["id"], ratchet_id="1")
    # A failed candidate: the tracked file is edited and a new file appears.
    (root / "core.py").write_text("VALUE = 999\n", encoding="utf-8")
    (root / "feature_new.py").write_text("BROKEN = True\n", encoding="utf-8")
    wp.error = f"pytest failed while reading token {_SECRET}"

    posted: dict = {}

    def fake_post(channel, cfg, body_obj, *, source_label="<relay>"):
        posted["channel"] = channel.name
        posted["body"] = body_obj
        return "sent"

    monkeypatch.setattr(channels, "_post_json", fake_post)

    autofix_calls: list[list[str]] = []
    profiles: list[str] = []
    notified: list[dict] = []

    def autofix(r, files, cfg=None):
        autofix_calls.append(list(files))
        return SimpleNamespace(verified=False)

    def repair(profile, w):
        profiles.append(profile)
        return False

    def notify(payload):
        notified.append(payload)
        return notify_campaign_event(
            [RelayChannel("desk", "ntfy", "https://ntfy.sh/topic")],
            "wp_escalated",
            {**payload, "campaign_id": "camp_e2e"},
            cfg=cfg)

    controller = RepairEscalationController(
        root, max_repair_attempts=2,
        worker_profile="worker_fast", escalation_profile="escalate_strong",
        autofix=autofix, repair=repair, verify=lambda w: False,
        notify=notify)
    outcome = controller.run(wp)

    # Deterministic autofix first, then exactly the 2-attempt worker cap, then
    # exactly one escalation to the stronger profile.
    assert autofix_calls == [["core.py"]]
    assert profiles == ["worker_fast", "worker_fast", "escalate_strong"]
    assert outcome.ok is False and outcome.status == "failed"
    assert outcome.repair_attempts == 2 and outcome.escalated is True
    assert wp.status == "failed" and wp.repair_attempts == 2
    assert wp.escalated is True

    # Clean rollback to the pre-WP snapshot: edited file restored, new file gone.
    assert (root / "core.py").read_text(encoding="utf-8") == "VALUE = 1\n"
    assert not (root / "feature_new.py").exists()

    # The failed candidate is preserved for operator inspection.
    assert outcome.failed_candidate_ref == f"checkpoint:{checkpoint['id']}"
    assert wp.micro_facts["failed_candidate_ref"] == \
        outcome.failed_candidate_ref

    # The --channels alert carried the escalation, scrubbed of the secret.
    assert notified and notified[0]["repair_attempts"] == 2
    assert posted["channel"] == "desk"
    body = posted["body"]
    assert body["kind"] == "campaign_alert"
    assert body["event"] == "campaign_wp_escalated"
    assert body["wp_id"] == "WP-1"
    assert body["repair_attempts"] == 2
    raw = json.dumps(body)
    assert _SECRET not in raw
    assert "[REDACTED]" in raw


# --------------------------------------------------------------------------- #
# 4. crash / restart resume end to end
# --------------------------------------------------------------------------- #

def test_crash_restart_resume_skips_applied_wp(tmp_path):
    root = _proj(tmp_path)
    plan = plan_campaign(
        "crash and resume",
        [
            WorkPackage("WP-1", target_files=["core.py"]),
            WorkPackage("WP-2", target_files=["docs.md"],
                        dependencies=["WP-1"]),
            WorkPackage("WP-3", target_files=["extra.md"],
                        dependencies=["WP-2"]),
        ],
        project_root=root, is_git=False, use_worktrees=False)
    approve_plan(plan)
    journal = CampaignJournal(root, plan.campaign_id, plan=plan)
    journal.save()

    first_run: list[str] = []

    def first_executor(wp, ctx):
        first_run.append(wp.wp_id)
        ctx.ws.write(wp.target_files[0],
                     _valid_content(wp.target_files[0], wp.wp_id))
        return {"ok": True, "summary": f"{wp.wp_id} applied"}

    runner = CampaignRunner(
        plan, cfg=Config(), wp_executor=first_executor,
        journal_hook=make_journal_hook(journal),
        event_callback=make_journal_event_callback(journal))
    runner.execute_wp(plan.work_packages[0])

    assert first_run == ["WP-1"]
    assert plan.work_packages[0].status == "applied"

    # Simulate a crash: WP-2 was running when the process died.
    wp2 = plan.work_packages[1]
    wp2.status = "running"
    wp2.checkpoint_id = "cp_interrupted"
    journal.mark_wp_running("WP-2")
    journal.record_wp(wp2)
    journal.save()
    assert journal.status == "running"

    loaded = load_campaign_journal(root, plan.campaign_id)
    assert loaded.plan is not None
    loaded_by_id = {w.wp_id: w for w in loaded.plan.work_packages}
    assert loaded_by_id["WP-1"].status == "applied"
    assert loaded_by_id["WP-2"].status == "running"

    recovered = prepare_resume(loaded)
    assert recovered == {"resumed": ["WP-2"], "rolled_back": []}
    assert loaded.status == "pending"
    assert loaded_by_id["WP-1"].status == "applied"   # completed work kept
    assert loaded_by_id["WP-2"].status == "pending"
    assert loaded_by_id["WP-2"].checkpoint_id == "cp_interrupted"

    resumed_run: list[str] = []

    def resumed_executor(wp, ctx):
        resumed_run.append(wp.wp_id)
        ctx.ws.write(wp.target_files[0],
                     _valid_content(wp.target_files[0], wp.wp_id))
        return {"ok": True, "summary": f"{wp.wp_id} applied"}

    events = make_journal_event_callback(loaded)
    runner2 = CampaignRunner(
        loaded.plan, cfg=Config(), wp_executor=resumed_executor,
        journal_hook=make_journal_hook(loaded), event_callback=events)
    summary = _campaign_resume_pending(runner2, loaded.plan, events)

    assert summary["ok"] is True
    assert resumed_run == ["WP-2", "WP-3"]       # WP-1 is never re-run
    assert summary["applied"] == ["WP-1", "WP-2", "WP-3"]
    assert loaded.status == "completed"

    final = load_campaign_journal(root, plan.campaign_id)
    assert final.status == "completed"
    assert all(rec["status"] == "applied"
               for rec in final.wp_records.values())


# --------------------------------------------------------------------------- #
# 5. manual takeover end to end
# --------------------------------------------------------------------------- #

def test_manual_takeover_then_resume_e2e(tmp_path):
    root = _proj(tmp_path)
    plan = plan_campaign(
        "operator takeover",
        [
            WorkPackage("WP-1", target_files=["core.py"]),
            WorkPackage("WP-2", target_files=["manual.txt"],
                        dependencies=["WP-1"]),
            WorkPackage("WP-3", target_files=["wp3.txt"],
                        dependencies=["WP-2"]),
        ],
        project_root=root, is_git=False, use_worktrees=False)
    approve_plan(plan)
    journal = CampaignJournal(root, plan.campaign_id, plan=plan)
    journal.save()

    def executor(wp, ctx):
        ctx.ws.write(wp.target_files[0],
                     _valid_content(wp.target_files[0], wp.wp_id))
        return {"ok": True, "summary": f"{wp.wp_id} applied"}

    runner = CampaignRunner(
        plan, cfg=Config(), wp_executor=executor,
        journal_hook=make_journal_hook(journal),
        event_callback=make_journal_event_callback(journal))
    runner.execute_wp(plan.work_packages[0])
    assert plan.work_packages[0].status == "applied"

    paused = pause_campaign(root, plan.campaign_id)
    assert paused["ok"] is True and paused["status"] == "paused"

    takeover = takeover_campaign(root, plan.campaign_id, "WP-2")
    assert takeover["ok"] is True
    assert takeover["takeover_wp_id"] == "WP-2"
    assert takeover["status"] == "paused"
    assert takeover["resume_banner"] is True
    assert takeover["mode"] == "task_diff"
    assert takeover["work_package"]["wp_id"] == "WP-2"

    # The operator applies the manual fix while the campaign is paused.
    manual_fix = "manual fix by operator\n"
    (root / "manual.txt").write_text(manual_fix, encoding="utf-8")

    resumed = resume_campaign(root, plan.campaign_id)
    assert resumed["ok"] is True
    assert resumed["cleared_takeover_wp_id"] == "WP-2"
    assert resumed["status"] == "pending"

    resumed_journal = load_campaign_journal(root, plan.campaign_id)
    assert resumed_journal.takeover_wp_id == ""
    assert resumed_journal.status == "pending"

    handled: list[str] = []

    def resumed_executor(wp, ctx):
        handled.append(wp.wp_id)
        if wp.wp_id == "WP-2":
            # The manual fix is visible and must be preserved, not redone.
            assert (ctx.root / "manual.txt").read_text(
                encoding="utf-8") == manual_fix
            return {"ok": True, "summary": "manual fix verified",
                    "no_change_needed": True}
        ctx.ws.write(wp.target_files[0], f"{wp.wp_id} applied\n")
        return {"ok": True, "summary": f"{wp.wp_id} applied"}

    events = make_journal_event_callback(resumed_journal)
    runner2 = CampaignRunner(
        resumed_journal.plan, cfg=Config(), wp_executor=resumed_executor,
        journal_hook=make_journal_hook(resumed_journal),
        event_callback=events)
    summary = _campaign_resume_pending(
        runner2, resumed_journal.plan, events)

    assert summary["ok"] is True
    assert handled == ["WP-2", "WP-3"]           # WP-1 was already applied
    assert resumed_journal.status == "completed"
    assert (root / "manual.txt").read_text(encoding="utf-8") == manual_fix
    assert (root / "wp3.txt").read_text(encoding="utf-8") == "WP-3 applied\n"

    final = load_campaign_journal(root, plan.campaign_id)
    assert final.status == "completed"
    assert final.takeover_wp_id == ""


# --------------------------------------------------------------------------- #
# 6. self-hosting bootstrap guard
# --------------------------------------------------------------------------- #

def test_self_hosting_bootstrap_guard_e2e(tmp_path, monkeypatch):
    root = tmp_path / "pedacito-src"
    (root / "pedacito").mkdir(parents=True)
    (root / "pedacito" / "__init__.py").write_text("", encoding="utf-8")
    (root / "pyproject.toml").write_text(
        '[project]\nname = "pedacito"\n', encoding="utf-8")

    # Editable in-place: the running package lives inside the target tree.
    monkeypatch.setattr(campaign_journal, "_active_package_dir",
                        lambda: str(root / "pedacito"))
    with pytest.raises(SelfHostingGuardError):
        check_self_hosting_safety(root)

    # An isolated builder package outside target_root is safe.
    builder_pkg = tmp_path / "builder" / "site-packages" / "pedacito"
    builder_pkg.mkdir(parents=True)
    monkeypatch.setattr(campaign_journal, "_active_package_dir",
                        lambda: str(builder_pkg))
    result = check_self_hosting_safety(root)
    assert result.safe is True
    assert result.is_self_target is True
    assert result.is_editable_in_place is False
    assert "isolated" in result.warning


# --------------------------------------------------------------------------- #
# 6b. auto_route_allow_hosted = False local-only boundary
# --------------------------------------------------------------------------- #

def _hosted_cfg(*, include_local: bool = False) -> Config:
    cfg = Config()
    cfg.auto_route_allow_hosted = False
    cfg.profiles = {
        "worker_hosted": {"base_url": "https://api.openai.com/v1",
                          "model": "gpt-4o"},
        "escalate_hosted": {"base_url": "https://api.anthropic.com/v1",
                            "model": "claude"},
        "gate_hosted": {"base_url": "https://api.deepseek.com/v1",
                        "model": "deepseek"},
    }
    if include_local:
        cfg.profiles["worker_local"] = {
            "base_url": "http://127.0.0.1:1234/v1", "model": "local-model"}
    cfg.roles = {"worker": "worker_hosted", "escalate": "escalate_hosted",
                 "gate": "gate_hosted"}
    cfg.active_profile = "worker_hosted"
    return cfg


def test_local_only_blocks_hosted_worker_escalation_gate():
    enforcer = ProfilePolicyEnforcer(_hosted_cfg(include_local=False))
    for role in ("worker", "escalation", "gate"):
        with pytest.raises(HostedRoutingBlockedError):
            enforcer.enforce_local_profile(role)

    local = ProfilePolicyEnforcer(_hosted_cfg(include_local=True))
    for role in ("worker", "escalation", "gate"):
        assert local.enforce_local_profile(role) == "worker_local"


def test_hosted_allowed_dispatches_local_worker_and_hosted_tier1_gate():
    cfg = _hosted_cfg(include_local=True)
    cfg.auto_route_allow_hosted = True
    cfg.profiles["gate_hosted"] = {
        "base_url": "https://api.deepseek.com/v1", "model": "deepseek"}
    cfg.roles = {"worker": "worker_local", "escalate": "escalate_hosted",
                 "gate": "gate_hosted"}
    cfg.active_profile = "worker_local"

    enforcer = ProfilePolicyEnforcer(cfg)
    assert enforcer.enforce_local_profile("worker") == "worker_local"
    assert enforcer.enforce_local_profile("escalation") == "escalate_hosted"
    assert enforcer.enforce_local_profile("gate") == "gate_hosted"

    calls: list = []
    evaluator = TieredGateEvaluator(
        profile_used="gate_hosted", enforcer=enforcer,
        llm_caller=_gate_caller(calls))
    decision = evaluator.evaluate(
        ReviewPacket(wp_id="WP-1", tier="tier1"), tier="tier1")

    assert decision.approved is True
    assert decision.tier == "tier1"
    assert decision.profile_used == "gate_hosted"
    assert evaluator.turns == 1
    assert len(calls) == 1 and calls[0]["tools"] == ()
