"""WP-9627 Repair 2 regressions:
1. Multi-WP real campaign runs (serial & worktree) reach authoritative Verified
   (exit 0) when all WPs pass, Partially verified (exit 2) when a subset is
   verified, Failed (exit 1) when a later WP breaks an earlier WP's check, and
   still invalidate on post-run external add/modify/delete.
2. Mid-run budget exhaustion in execute_wp and wave-boundary run() records
   store.record_budget_exhausted (not blocker) -> canonical Budget exhausted
   (exit 5), preserving Failed > Blocked > Budget precedence.
3. Bounded non-blocking fixes: refused paused campaign run exits nonzero,
   gate approve clears stale gated failure without fabricating Verified,
   Windows lock non-contention/timeout fail closed, and CLI/TUI list surface
   verdict state.
"""
from __future__ import annotations

import errno
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import pedacito.campaign as campaign_mod  # noqa: E402
import pedacito.completion_verdict as cv  # noqa: E402
from pedacito import campaign_cockpit as cockpit  # noqa: E402
from pedacito.campaign import (  # noqa: E402
    CampaignRunner,
    approve_plan,
    plan_campaign,
)
from pedacito.campaign_journal import load_campaign_journal  # noqa: E402
from pedacito.cli import dispatch  # noqa: E402
from pedacito.completion_verdict import (  # noqa: E402
    BLOCKED,
    BUDGET_EXHAUSTED,
    EXIT_CODES,
    FAILED,
    IMPLEMENTED,
    PARTIALLY_VERIFIED,
    VERIFIED,
    CompletionVerdictError,
    CompletionVerdictStore,
)
from pedacito.config import Config  # noqa: E402


def _run(capsys, argv):
    code = dispatch.main(argv)
    out, err = capsys.readouterr()
    return code, out, err


def _plan_approve(capsys, monkeypatch, tmp_path, *, work_packages,
                  goal="Multi-WP repair", extra_args=()):
    monkeypatch.chdir(tmp_path)
    spec = tmp_path / "spec.json"
    spec.write_text(json.dumps({
        "goal": goal,
        "work_packages": work_packages,
    }), encoding="utf-8")
    code, out, err = _run(
        capsys, ["campaign", "plan", "--spec", str(spec), *extra_args, "--json"])
    assert code == 0, err
    cid = json.loads(out)["campaign_id"]
    code, out, err = _run(capsys, ["campaign", "approve", cid])
    assert code == 0, err
    return cid


def _check_file_cmd(rel: str, expected: str | None = None) -> str:
    if expected is None:
        return (
            f"python -c \"import pathlib; raise SystemExit("
            f"0 if pathlib.Path('{rel}').is_file() else 1)\""
        )
    return (
        f"python -c \"import pathlib; p = pathlib.Path('{rel}'); "
        f"raise SystemExit(0 if p.is_file() and "
        f"p.read_text(encoding='utf-8').strip() == '{expected}' else 1)\""
    )


def _git(root: Path, *args: str) -> str:
    env = dict(os.environ)
    env.update({
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_AUTHOR_NAME": "pedacito",
        "GIT_AUTHOR_EMAIL": "pedacito@localhost",
        "GIT_COMMITTER_NAME": "pedacito",
        "GIT_COMMITTER_EMAIL": "pedacito@localhost",
    })
    proc = subprocess.run(
        ["git", *args], cwd=str(root), env=env,
        capture_output=True, text=True, encoding="utf-8", check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return (proc.stdout or "").strip()


# --------------------------------------------------------------------------- #
# 1. Multi-WP real campaign runs (serial, partial, cross-WP regression, git)
# --------------------------------------------------------------------------- #

def test_multi_wp_serial_all_green_verified_exit_0_and_post_run_invalidates(
        tmp_path, capsys, monkeypatch):
    wps = [
        {
            "wp_id": "WP-1",
            "title": "Create alpha",
            "target_files": ["alpha.txt"],
            "test_command": _check_file_cmd("alpha.txt", "alpha=1"),
        },
        {
            "wp_id": "WP-2",
            "title": "Create beta",
            "target_files": ["beta.txt"],
            "dependencies": ["WP-1"],
            "test_command": _check_file_cmd("beta.txt", "beta=2"),
        },
    ]
    cid = _plan_approve(capsys, monkeypatch, tmp_path, work_packages=wps)

    def factory(cfg, *, index=None, enforcer=None):
        def executor(wp, ctx):
            if wp.wp_id == "WP-1":
                ctx.ws.write("alpha.txt", "alpha=1\n")
                return {"ok": True, "summary": "wrote alpha",
                        "changed_files": ["alpha.txt"]}
            ctx.ws.write("beta.txt", "beta=2\n")
            return {"ok": True, "summary": "wrote beta",
                    "changed_files": ["beta.txt"]}
        return executor

    monkeypatch.setattr(campaign_mod, "build_agent_wp_executor", factory)
    code, out, err = _run(capsys, ["campaign", "run", cid, "--json"])
    assert code == 0, (out, err)
    payload = json.loads(out)
    assert payload["ok"] is True
    assert payload["status"] == "done"
    assert payload["verdict"]["state"] == VERIFIED
    assert payload["verdict"]["exit_code"] == 0
    assert payload["verdict"]["verified"] is True
    assert payload["verdict"]["authoritative"] is True
    assert payload["verdict"]["evidence_tasks"] == ["WP-1", "WP-2"]
    assert [r["state"] for r in payload["verdict"]["work_packages"]] == [
        VERIFIED, VERIFIED]
    journal = load_campaign_journal(tmp_path, cid)
    assert journal.status == "completed"

    # Post-run external untracked file invalidates BOTH WPs -> nonzero.
    stray = tmp_path / "stray_untracked.py"
    stray.write_text("boom = 1\n", encoding="utf-8")
    code, out, err = _run(capsys, ["campaign", "status", cid, "--json"])
    assert code == 0, err
    status = json.loads(out)
    assert status["verdict"]["state"] != VERIFIED
    assert status["verdict"]["verified"] is False
    assert status["verdict"]["exit_code"] != 0
    store = cockpit.verdict_store(tmp_path, cid)
    for wid in ("WP-1", "WP-2"):
        ev = store.evaluate(wid)
        assert ev["state"] != VERIFIED
        assert any(c["status"] == "invalidated" for c in ev["checks"])
        assert any(c.get("invalidated_reason") == "new_file_after_pass"
                   for c in ev["checks"])

    # Post-run modify and delete also invalidate freshly verified multi-WP runs.
    stray.unlink()
    for wid, target, expected in (
            ("WP-1", "alpha.txt", "alpha=1"),
            ("WP-2", "beta.txt", "beta=2")):
        store.record_check_result(
            wid, "campaign-verify", exit_code=0, output="re-verified",
            command=_check_file_cmd(target, expected), source="campaign-runner")
    assert cockpit.campaign_verdict_payload(tmp_path, cid)["state"] == VERIFIED
    (tmp_path / "alpha.txt").write_text("alpha=tampered\n", encoding="utf-8")
    mod_verdict = cockpit.campaign_verdict_payload(tmp_path, cid)
    assert mod_verdict["state"] != VERIFIED and mod_verdict["exit_code"] != 0

    (tmp_path / "alpha.txt").write_text("alpha=1\n", encoding="utf-8")
    for wid, target, expected in (
            ("WP-1", "alpha.txt", "alpha=1"),
            ("WP-2", "beta.txt", "beta=2")):
        store.record_check_result(
            wid, "campaign-verify", exit_code=0, output="re-verified",
            command=_check_file_cmd(target, expected), source="campaign-runner")
    assert cockpit.campaign_verdict_payload(tmp_path, cid)["state"] == VERIFIED
    (tmp_path / "beta.txt").unlink()
    del_verdict = cockpit.campaign_verdict_payload(tmp_path, cid)
    assert del_verdict["state"] != VERIFIED and del_verdict["exit_code"] != 0


def test_multi_wp_serial_partial_verification_exits_2(
        tmp_path, capsys, monkeypatch):
    wps = [
        {
            "wp_id": "WP-1",
            "title": "Verified package",
            "target_files": ["alpha.txt"],
            "test_command": _check_file_cmd("alpha.txt"),
        },
        {
            "wp_id": "WP-2",
            "title": "Unverified package (no explicit test)",
            "target_files": ["beta.txt"],
            "dependencies": ["WP-1"],
        },
    ]
    cid = _plan_approve(capsys, monkeypatch, tmp_path, work_packages=wps)

    def factory(cfg, *, index=None, enforcer=None):
        def executor(wp, ctx):
            rel = "alpha.txt" if wp.wp_id == "WP-1" else "beta.txt"
            ctx.ws.write(rel, f"{wp.wp_id}\n")
            return {"ok": True, "summary": f"wrote {rel}",
                    "changed_files": [rel]}
        return executor

    monkeypatch.setattr(campaign_mod, "build_agent_wp_executor", factory)
    code, out, err = _run(capsys, ["campaign", "run", cid, "--json"])
    assert code == EXIT_CODES[PARTIALLY_VERIFIED], (out, err)
    payload = json.loads(out)
    assert payload["ok"] is False
    assert payload["verdict"]["state"] == PARTIALLY_VERIFIED
    assert payload["verdict"]["verified"] is False
    by_wp = {r["wp_id"]: r["state"]
             for r in payload["verdict"]["work_packages"]}
    assert by_wp == {"WP-1": VERIFIED, "WP-2": IMPLEMENTED}
    journal = load_campaign_journal(tmp_path, cid)
    assert journal.status == "failed"


def test_multi_wp_cross_wp_regression_fails_final_reverification(
        tmp_path, capsys, monkeypatch):
    wps = [
        {
            "wp_id": "WP-1",
            "title": "Write good invariant",
            "target_files": ["shared.txt"],
            "test_command": _check_file_cmd("shared.txt", "good"),
        },
        {
            "wp_id": "WP-2",
            "title": "Break shared invariant",
            "target_files": ["other.txt"],
            "dependencies": ["WP-1"],
            "test_command": _check_file_cmd("other.txt", "ok"),
        },
    ]
    cid = _plan_approve(capsys, monkeypatch, tmp_path, work_packages=wps)

    def factory(cfg, *, index=None, enforcer=None):
        def executor(wp, ctx):
            if wp.wp_id == "WP-1":
                ctx.ws.write("shared.txt", "good\n")
                return {"ok": True, "summary": "wrote good",
                        "changed_files": ["shared.txt"]}
            ctx.ws.write("shared.txt", "broken\n")
            ctx.ws.write("other.txt", "ok\n")
            return {"ok": True, "summary": "broke shared",
                    "changed_files": ["shared.txt", "other.txt"]}
        return executor

    monkeypatch.setattr(campaign_mod, "build_agent_wp_executor", factory)
    code, out, err = _run(capsys, ["campaign", "run", cid, "--json"])
    assert code == EXIT_CODES[FAILED], (out, err)
    payload = json.loads(out)
    assert payload["ok"] is False
    assert payload["verdict"]["state"] == FAILED
    by_wp = {r["wp_id"]: r["state"]
             for r in payload["verdict"]["work_packages"]}
    assert by_wp["WP-1"] == FAILED
    assert load_campaign_journal(tmp_path, cid).status == "failed"


@pytest.mark.skipif(shutil.which("git") is None, reason="git is unavailable")
def test_multi_wp_worktree_mode_all_green_verified_and_post_run_invalidates(
        tmp_path, capsys, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "checkout", "-b", "feat/multi-wp")
    (repo / "README.md").write_text("# repo\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "initial")

    spec = tmp_path / "spec.json"  # outside repo so git tree stays clean
    spec.write_text(json.dumps({
        "goal": "Parallel worktree multi-WP",
        "work_packages": [
            {
                "wp_id": "WP-1",
                "title": "Alpha module",
                "target_files": ["alpha.txt"],
                "test_command": _check_file_cmd("alpha.txt", "alpha=1"),
            },
            {
                "wp_id": "WP-2",
                "title": "Beta module",
                "target_files": ["beta.txt"],
                "test_command": _check_file_cmd("beta.txt", "beta=2"),
            },
        ],
    }), encoding="utf-8")

    monkeypatch.chdir(repo)
    code, out, err = _run(
        capsys, ["campaign", "plan", "--spec", str(spec), "--json"])
    assert code == 0, err
    plan_payload = json.loads(out)
    assert plan_payload["is_git"] is True
    assert plan_payload["use_worktrees"] is True
    cid = plan_payload["campaign_id"]
    code, out, err = _run(capsys, ["campaign", "approve", cid])
    assert code == 0, err

    def factory(cfg, *, index=None, enforcer=None):
        def executor(wp, ctx):
            if wp.wp_id == "WP-1":
                ctx.ws.write("alpha.txt", "alpha=1\n")
                return {"ok": True, "summary": "alpha",
                        "changed_files": ["alpha.txt"]}
            ctx.ws.write("beta.txt", "beta=2\n")
            return {"ok": True, "summary": "beta",
                    "changed_files": ["beta.txt"]}
        return executor

    monkeypatch.setattr(campaign_mod, "build_agent_wp_executor", factory)
    code, out, err = _run(capsys, ["campaign", "run", cid, "--json"])
    assert code == 0, (out, err)
    payload = json.loads(out)
    assert payload["ok"] is True
    assert payload["verdict"]["state"] == VERIFIED
    assert payload["verdict"]["verified"] is True
    assert [r["state"] for r in payload["verdict"]["work_packages"]] == [
        VERIFIED, VERIFIED]
    assert (repo / "alpha.txt").is_file() and (repo / "beta.txt").is_file()
    assert load_campaign_journal(repo, cid).status == "completed"

    # Post-run untracked file still invalidates both WPs.
    (repo / "later_untracked.py").write_text("x = 9\n", encoding="utf-8")
    verdict = cockpit.campaign_verdict_payload(repo, cid)
    assert verdict["state"] != VERIFIED
    assert verdict["verified"] is False
    assert verdict["exit_code"] != 0


# --------------------------------------------------------------------------- #
# 2. Mid-run budget exhaustion (execute_wp, run() wave boundary, precedence)
# --------------------------------------------------------------------------- #

def test_execute_wp_mid_run_budget_stop_records_budget_exhausted_not_blocker(
        tmp_path):
    plan = plan_campaign(
        "Budget execute_wp",
        [
            {"wp_id": "WP-1", "title": "First", "target_files": ["a.txt"],
             "test_command": _check_file_cmd("a.txt")},
            {"wp_id": "WP-2", "title": "Second", "target_files": ["b.txt"],
             "test_command": _check_file_cmd("b.txt")},
        ],
        project_root=tmp_path, is_git=False, use_worktrees=False, max_cost=1.0,
    )
    approve_plan(plan)
    store = CompletionVerdictStore(tmp_path / "verdict.json", root=tmp_path)

    def executor(wp, ctx):
        ctx.ws.write("a.txt", "ok\n")
        return {"ok": True, "changed_files": ["a.txt"], "cost_usd": 1.25}

    runner = CampaignRunner(
        plan, cfg=Config(), wp_executor=executor,
        run_test_commands=True, verdict_store=store)
    res1 = runner.execute_wp(plan.work_packages[0])
    assert res1["ok"] is True
    res2 = runner.execute_wp(plan.work_packages[1])
    assert res2["ok"] is False
    assert res2["budget"] == "budget_exceeded"
    assert plan.work_packages[1].status == "paused"

    ev2 = store.evaluate("WP-2")
    assert ev2["state"] == BUDGET_EXHAUSTED
    assert ev2["exit_code"] == EXIT_CODES[BUDGET_EXHAUSTED]
    assert any(s.get("code") == "budget_exhausted"
               for s in ev2["stop_reasons"])
    assert not any(c.get("status") == "blocked" for c in ev2["checks"])

    report = store.campaign_report(["WP-1", "WP-2"])
    assert report["state"] == BUDGET_EXHAUSTED
    assert report["exit_code"] == EXIT_CODES[BUDGET_EXHAUSTED]


def test_run_wave_boundary_cost_and_deadline_budget_exhausted_exit_5(
        tmp_path, capsys, monkeypatch):
    wps = [
        {
            "wp_id": "WP-1",
            "title": "Spend full budget",
            "target_files": ["a.txt"],
            "test_command": _check_file_cmd("a.txt"),
        },
        {
            "wp_id": "WP-2",
            "title": "Remaining after budget",
            "target_files": ["b.txt"],
            "dependencies": ["WP-1"],
            "test_command": _check_file_cmd("b.txt"),
        },
    ]
    cid = _plan_approve(
        capsys, monkeypatch, tmp_path, work_packages=wps,
        extra_args=("--max-cost", "1.0"))

    def factory(cfg, *, index=None, enforcer=None):
        def executor(wp, ctx):
            ctx.ws.write("a.txt", "ok\n")
            return {"ok": True, "summary": "spent",
                    "changed_files": ["a.txt"], "cost_usd": 1.50}
        return executor

    monkeypatch.setattr(campaign_mod, "build_agent_wp_executor", factory)
    code, out, err = _run(capsys, ["campaign", "run", cid, "--json"])
    assert code == EXIT_CODES[BUDGET_EXHAUSTED], (out, err)
    payload = json.loads(out)
    assert payload["ok"] is False
    assert payload["verdict"]["state"] == BUDGET_EXHAUSTED
    assert payload["verdict"]["exit_code"] == 5
    store = cockpit.verdict_store(tmp_path, cid)
    assert store.evaluate("WP-1")["state"] == VERIFIED
    assert store.evaluate("WP-2")["state"] == BUDGET_EXHAUSTED
    assert load_campaign_journal(tmp_path, cid).status == "paused"

    # Also verify deadline stop in CampaignRunner.run() directly (no journal).
    root2 = tmp_path / "deadline_proj"
    root2.mkdir()
    plan2 = plan_campaign(
        "Deadline stop",
        [
            {"wp_id": "WP-1", "title": "First", "target_files": ["a.txt"],
             "test_command": _check_file_cmd("a.txt")},
            {"wp_id": "WP-2", "title": "Second", "target_files": ["b.txt"],
             "dependencies": ["WP-1"],
             "test_command": _check_file_cmd("b.txt")},
        ],
        project_root=root2, is_git=False, use_worktrees=False, max_minutes=1.0,
    )
    approve_plan(plan2)
    store2 = CompletionVerdictStore(root2 / "verdict.json", root=root2)
    runner2: list[CampaignRunner] = []

    def deadline_exec(wp, ctx):
        ctx.ws.write("a.txt", "ok\n")
        # Push start time into the past so wave-2 hits the wall-clock deadline.
        runner2[0]._started_monotonic = time.monotonic() - 120.0
        return {"ok": True, "changed_files": ["a.txt"]}

    r2 = CampaignRunner(
        plan2, cfg=Config(), wp_executor=deadline_exec,
        run_test_commands=True, verdict_store=store2)
    runner2.append(r2)
    summary2 = r2.run()
    assert summary2["ok"] is False
    assert summary2["verdict_state"] == BUDGET_EXHAUSTED
    assert store2.evaluate("WP-2")["state"] == BUDGET_EXHAUSTED
    assert store2.campaign_report(["WP-1", "WP-2"])["exit_code"] == 5


def test_mid_run_budget_exhaustion_preserves_failed_and_blocked_precedence(
        tmp_path):
    # 1) Failed > Budget exhausted
    root_f = tmp_path / "failed_prec"
    root_f.mkdir()
    plan_f = plan_campaign(
        "Failed beats budget",
        [
            {"wp_id": "WP-1", "title": "Fails and spends",
             "target_files": ["a.txt"],
             "test_command": "python -c \"raise SystemExit(1)\""},
            {"wp_id": "WP-2", "title": "Stops on budget",
             "target_files": ["b.txt"],
             "test_command": _check_file_cmd("b.txt")},
        ],
        project_root=root_f, is_git=False, use_worktrees=False, max_cost=1.0,
    )
    approve_plan(plan_f)
    store_f = CompletionVerdictStore(root_f / "verdict.json", root=root_f)

    def fail_spend(wp, ctx):
        ctx.ws.write("a.txt", "bad\n")
        return {"ok": True, "changed_files": ["a.txt"], "cost_usd": 2.0}

    runner_f = CampaignRunner(
        plan_f, cfg=Config(), wp_executor=fail_spend,
        run_test_commands=True, verdict_store=store_f)
    summary_f = runner_f.run()
    assert summary_f["ok"] is False
    assert summary_f["verdict_state"] == FAILED
    report_f = store_f.campaign_report(["WP-1", "WP-2"])
    assert report_f["state"] == FAILED
    assert report_f["exit_code"] == EXIT_CODES[FAILED]
    assert any(s.get("code") == "budget_exhausted"
               for s in report_f["stop_reasons"])

    # 2) Blocked > Budget exhausted
    root_b = tmp_path / "blocked_prec"
    root_b.mkdir()
    plan_b = plan_campaign(
        "Blocked beats budget",
        [
            {"wp_id": "WP-1", "title": "Blocked by lock",
             "target_files": ["a.txt"]},
            {"wp_id": "WP-2", "title": "Stops on deadline",
             "target_files": ["b.txt"]},
        ],
        project_root=root_b, is_git=False, use_worktrees=False, max_minutes=1.0,
    )
    approve_plan(plan_b)
    store_b = CompletionVerdictStore(root_b / "verdict.json", root=root_b)

    class BusyBlackboard:
        def acquire_lock(self, scope, rel, holder, reason=""):
            return (False, None)

        def release_lock(self, scope, rel, holder):
            return None

        def publish(self, *args, **kwargs):
            return None

    runner_b = CampaignRunner(
        plan_b, cfg=Config(), blackboard=BusyBlackboard(),
        wp_executor=lambda wp, ctx: {"ok": True, "changed_files": ["b.txt"]},
        run_test_commands=True, verdict_store=store_b)

    orig_emit = runner_b._emit

    def expire_after_first(name, wp, data=None):
        orig_emit(name, wp, data)
        if name == "wp_end" and wp is not None and wp.wp_id == "WP-1":
            runner_b._started_monotonic = time.monotonic() - 120.0

    runner_b._emit = expire_after_first
    summary_b = runner_b.run()
    assert summary_b["ok"] is False
    assert summary_b["verdict_state"] == BLOCKED
    report_b = store_b.campaign_report(["WP-1", "WP-2"])
    assert report_b["state"] == BLOCKED
    assert report_b["exit_code"] == EXIT_CODES[BLOCKED]
    assert any(s.get("code") == "budget_exhausted"
               for s in report_b["stop_reasons"])


def test_cockpit_run_campaign_mid_run_budget_does_not_mark_downstream_blocked(
        tmp_path, monkeypatch):
    plan_res = cockpit.plan_campaign_action(
        tmp_path, "Chain budget",
        [
            {"wp_id": "WP-1", "title": "Step 1", "target_files": ["a.txt"],
             "test_command": _check_file_cmd("a.txt")},
            {"wp_id": "WP-2", "title": "Step 2", "target_files": ["b.txt"],
             "dependencies": ["WP-1"],
             "test_command": _check_file_cmd("b.txt")},
            {"wp_id": "WP-3", "title": "Step 3", "target_files": ["c.txt"],
             "dependencies": ["WP-2"],
             "test_command": _check_file_cmd("c.txt")},
        ],
        max_cost=1.0, use_worktrees=False,
    )
    cid = plan_res["campaign_id"]
    cockpit.approve_campaign(tmp_path, cid)

    def executor(wp, ctx):
        ctx.ws.write("a.txt", "ok\n")
        return {"ok": True, "changed_files": ["a.txt"], "cost_usd": 1.5}

    summary = cockpit.run_campaign(
        tmp_path, cid, cfg=Config(), wp_executor=executor)
    assert summary["ok"] is False
    assert summary["verdict"]["state"] == BUDGET_EXHAUSTED
    assert summary["verdict"]["exit_code"] == EXIT_CODES[BUDGET_EXHAUSTED]
    assert summary["blocked"] == []
    store = cockpit.verdict_store(tmp_path, cid)
    assert store.evaluate("WP-2")["state"] == BUDGET_EXHAUSTED
    assert store.evaluate("WP-3")["state"] == BUDGET_EXHAUSTED


# --------------------------------------------------------------------------- #
# 3. Non-blocking fixes
# --------------------------------------------------------------------------- #

def test_paused_campaign_run_refusal_never_exits_zero_even_when_verified(
        tmp_path, capsys, monkeypatch):
    cid = _plan_approve(
        capsys, monkeypatch, tmp_path,
        work_packages=[{
            "wp_id": "WP-1", "title": "Ship", "target_files": ["a.txt"],
            "test_command": _check_file_cmd("a.txt"),
        }],
    )
    (tmp_path / "a.txt").write_text("ok\n", encoding="utf-8")
    store = cockpit.verdict_store(tmp_path, cid)
    store.create_task(
        "WP-1", objective="Ship",
        requirements=[{"id": "R1", "text": "Ship", "mandatory": True}],
        checks=[{"id": "campaign-verify", "requirement_ids": ["R1"],
                 "command": _check_file_cmd("a.txt"),
                 "files": ["a.txt"], "protected": True}],
        revision="rev-1", changed_files=["a.txt"])
    store.record_check_result("WP-1", "campaign-verify", exit_code=0,
                              output="ok", covered_requirement_ids=["R1"])
    assert cockpit.campaign_verdict_payload(tmp_path, cid)["state"] == VERIFIED
    cockpit.pause_campaign(tmp_path, cid)

    code, out, err = _run(capsys, ["campaign", "run", cid])
    assert code != 0
    assert "is paused" in err


def test_gate_campaign_approve_clears_stale_gated_failure_without_fabricating_verified(
        tmp_path):
    plan_res = cockpit.plan_campaign_action(
        tmp_path, "Gated WP",
        [{"wp_id": "WP-1", "title": "Needs gate", "target_files": ["a.txt"]}],
        use_worktrees=False,
    )
    cid = plan_res["campaign_id"]
    cockpit.approve_campaign(tmp_path, cid)
    (tmp_path / "a.txt").write_text("ok\n", encoding="utf-8")
    journal = load_campaign_journal(tmp_path, cid)
    journal.plan.work_packages[0].status = "gated"
    journal.wp_records["WP-1"]["status"] = "gated"
    journal.save()

    store = cockpit.verdict_store(tmp_path, cid)
    store.create_task(
        "WP-1", objective="Needs gate",
        requirements=[{"id": "R1", "text": "Needs gate", "mandatory": True}],
        checks=[{"id": "campaign-verify", "requirement_ids": ["R1"],
                 "command": "", "files": [], "protected": True}],
        revision="rev-1", changed_files=["a.txt"])
    store.record_check_result("WP-1", "campaign-verify", exit_code=1,
                              output="blocked by campaign gate",
                              source="campaign-runner")
    assert cockpit.campaign_verdict_payload(tmp_path, cid)["state"] == FAILED

    res = cockpit.gate_campaign(tmp_path, cid, "WP-1", "approve",
                                reason="looks good")
    assert res["ok"] is True
    assert res["status"] == "applied"
    # No longer stuck in stale Failed, and NEVER fabricated as Verified.
    after = cockpit.campaign_verdict_payload(tmp_path, cid)
    assert after["state"] == IMPLEMENTED
    assert after["verified"] is False
    assert after["exit_code"] == EXIT_CODES[IMPLEMENTED]


def test_windows_lock_non_contention_oserror_and_timeout_fail_closed(
        tmp_path, monkeypatch):
    class BadFdMsvcrt:
        LK_NBLCK = 1
        LK_UNLCK = 0

        def __init__(self, err):
            self.err = err
            self.calls = 0

        def locking(self, fd, mode, nbytes):
            self.calls += 1
            raise self.err

    monkeypatch.setattr(cv, "_WINDOWS", True)
    monkeypatch.setattr(cv.time, "sleep", lambda _s: None)

    # Non-contention errno fails immediately without spinning.
    bad = BadFdMsvcrt(OSError(errno.EBADF, "bad file descriptor"))
    monkeypatch.setattr(cv, "msvcrt", bad)
    with pytest.raises(CompletionVerdictError, match="cannot acquire"):
        CompletionVerdictStore(tmp_path / "s1.json", root=tmp_path)
    assert bad.calls == 1

    # Persistent contention fails closed once attempts cap is reached.
    busy = BadFdMsvcrt(OSError(errno.EACCES, "locked"))
    monkeypatch.setattr(cv, "msvcrt", busy)
    monkeypatch.setattr(cv, "_WIN_LOCK_MAX_ATTEMPTS", 3)
    with pytest.raises(CompletionVerdictError, match="timed out"):
        CompletionVerdictStore(tmp_path / "s2.json", root=tmp_path)
    assert busy.calls == 3


def test_cli_and_tui_campaign_list_surface_verdict_state(
        tmp_path, capsys, monkeypatch):
    cid = _plan_approve(
        capsys, monkeypatch, tmp_path,
        work_packages=[{
            "wp_id": "WP-1", "title": "List check", "target_files": ["a.txt"],
            "test_command": _check_file_cmd("a.txt"),
        }],
    )
    code, out, err = _run(capsys, ["campaign", "list", "--json"])
    assert code == 0, err
    rows = json.loads(out)["campaigns"]
    assert rows[0]["campaign_id"] == cid
    assert rows[0]["verdict"]["state"] == IMPLEMENTED
    assert rows[0]["verdict"]["authoritative"] is False

    code, out, err = _run(capsys, ["campaign", "list"])
    assert code == 0, err
    assert "verdict=Implemented" in out

    # TUI /campaign list also surfaces verdict state.
    import io
    from pedacito.tui import TuiSession
    session = TuiSession(tmp_path, Config(), headless=True, stdout=io.StringIO())
    try:
        session.handle_line("/campaign list")
        tui_text = "\n".join(line for _kind, line in session.transcript)
        assert cid in tui_text
        assert "[Implemented]" in tui_text
    finally:
        session.close()
