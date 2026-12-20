"""R-104 regression tests for the campaign dogfood fixes (F-06, F-07, F-11, F-14).

Deterministic, offline coverage for the four defects fixed in Repair Work
Package R-104:

* F-06: ``campaign plan --profile`` persists the planning profile and
  ``run``/``resume`` inherit it when no explicit ``--profile`` is passed.
* F-07: a live ``campaign status`` / cockpit ledger counts in-flight elapsed
  wall-clock instead of a stale ``0.0s`` while a WP is running.
* F-11: repair-context (review-packet) prose is fenced inside the canonical
  handoff delimiters so the coverage miner never treats it as this WP's core
  requirements.
* F-14: ``campaign plan`` console output shows each WP's thinking level.
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from pedacito.campaign import (  # noqa: E402
    CampaignPlan,
    WorkPackage,
    WPExecutionContext,
    _wp_task_text,
    plan_campaign,
)
from pedacito.campaign_journal import CampaignJournal, load_campaign_journal  # noqa: E402
from pedacito.cli import cmd_campaign, dispatch  # noqa: E402
from pedacito.config import Config  # noqa: E402


def _run(capsys, argv):
    code = dispatch.main(argv)
    out, err = capsys.readouterr()
    return code, out, err


# --------------------------------------------------------------------------- #
# F-06: planning --profile is persisted and inherited by run/resume
# --------------------------------------------------------------------------- #

def test_campaign_plan_persists_profile_metadata(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    code, out, err = _run(
        capsys, ["campaign", "plan", "Improve the docs", "--profile", "qwopus",
                 "--json"])
    assert code == 0, err
    cid = json.loads(out)["campaign_id"]
    journal = load_campaign_journal(tmp_path, cid)
    assert journal.plan.metadata.get("profile") == "qwopus"


def test_campaign_plan_without_profile_leaves_no_metadata(tmp_path, monkeypatch,
                                                          capsys):
    monkeypatch.chdir(tmp_path)
    code, out, err = _run(
        capsys, ["campaign", "plan", "Improve the docs", "--json"])
    assert code == 0, err
    cid = json.loads(out)["campaign_id"]
    journal = load_campaign_journal(tmp_path, cid)
    assert (journal.plan.metadata or {}).get("profile") in (None, "")


def test_campaign_resolve_profile_prefers_explicit_override(tmp_path):
    plan = CampaignPlan("camp_x", "goal", project_root=".")
    plan.metadata["profile"] = "qwopus"
    journal = CampaignJournal(tmp_path, "camp_x", plan=plan)

    assert cmd_campaign._campaign_resolve_profile(
        SimpleNamespace(profile="inkling"), journal) == "inkling"
    assert cmd_campaign._campaign_resolve_profile(
        SimpleNamespace(profile="  "), journal) == "qwopus"
    # No `profile` attribute at all still falls back to the persisted profile.
    assert cmd_campaign._campaign_resolve_profile(
        SimpleNamespace(), journal) == "qwopus"


def test_campaign_execute_inherits_persisted_profile(tmp_path, monkeypatch,
                                                     capsys):
    """`run`/`resume` without --profile must apply the profile saved at plan
    time before the worker config is built (F-06)."""
    import pedacito.campaign as campaign_mod

    test_command = (
        "python -c \"import pathlib; p = pathlib.Path('out.txt'); "
        "raise SystemExit(0 if p.is_file() and "
        "p.read_text(encoding='utf-8').strip() == 'applied' else 1)\"")
    plan = CampaignPlan("camp_test", "goal", project_root=str(tmp_path))
    plan.metadata["profile"] = "qwopus"
    plan.approved = True
    plan.work_packages = [WorkPackage(
        "WP-1", title="wire it", target_files=["out.txt"],
        test_command=test_command,
        micro_facts={"_test_command_explicit": True})]
    journal = CampaignJournal(tmp_path, "camp_test", plan=plan)
    journal.save()

    seen: dict = {}

    def fake_light_config(args):
        seen["profile"] = getattr(args, "profile", None)
        return Config()

    monkeypatch.setattr(cmd_campaign, "_light_config", fake_light_config)
    monkeypatch.setattr(cmd_campaign, "_campaign_self_hosting_result",
                        lambda root, allow_unsafe: (None, None))

    def fake_gate_stack(root, cfg):
        from pedacito.campaign_gates import (ProfilePolicyEnforcer,
                                             RepairEscalationController)
        enforcer = ProfilePolicyEnforcer(cfg)
        controller = RepairEscalationController(
            root, cfg=cfg, enforcer=enforcer, max_repair_attempts=2)
        return None, enforcer, controller

    monkeypatch.setattr(cmd_campaign, "_campaign_gate_stack", fake_gate_stack)
    monkeypatch.setattr(campaign_mod, "load_or_build_index",
                        lambda root, cfg=None: None)

    def fake_executor_factory(cfg, *, index=None, enforcer=None):
        def executor(wp, ctx):
            ctx.ws.write("out.txt", "applied\n")
            return {"ok": True, "summary": "applied",
                    "changed_files": ["out.txt"]}
        return executor

    monkeypatch.setattr(campaign_mod, "build_agent_wp_executor",
                        fake_executor_factory)

    args = SimpleNamespace(root=str(tmp_path), campaign_id="camp_test",
                           profile="", allow_unsafe_self_edit=False,
                           channels=None, json=False)
    code = cmd_campaign._campaign_execute(args, journal, resume=False)
    assert code == 0
    assert seen["profile"] == "qwopus"
    assert journal.status == "completed"
    assert journal.wp_records["WP-1"]["status"] == "applied"

    # An explicit --profile override always wins over the persisted one.
    seen.clear()
    args = SimpleNamespace(root=str(tmp_path), campaign_id="camp_test",
                           profile="inkling", allow_unsafe_self_edit=False,
                           channels=None, json=False)
    journal2 = load_campaign_journal(tmp_path, "camp_test")
    assert cmd_campaign._campaign_execute(args, journal2, resume=False) == 0
    assert seen["profile"] == "inkling"


# --------------------------------------------------------------------------- #
# F-07: live in-flight elapsed seconds
# --------------------------------------------------------------------------- #

def test_live_elapsed_seconds_counts_inflight_wp(tmp_path):
    plan = plan_campaign("g", [WorkPackage("WP-1")], project_root=tmp_path,
                         is_git=False)
    journal = CampaignJournal(tmp_path, plan.campaign_id, plan=plan)
    journal.status = "running"
    journal.wp_records["WP-1"]["status"] = "running"
    journal.wp_records["WP-1"]["started_at"] = "2026-01-01T00:00:00Z"
    journal.ledger.elapsed_seconds = 10.0

    start = datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp()
    now = start + 25.0
    assert journal.live_elapsed_seconds(now=now) == pytest.approx(35.0)

    # Completion folds the wall-clock into elapsed_seconds; the live adder must
    # stop, so the finished run is never double-counted.
    journal.status = "completed"
    journal.add_elapsed(30.0)
    assert journal.live_elapsed_seconds(now=now + 1000.0) == pytest.approx(40.0)


def test_live_elapsed_seconds_not_running_is_base(tmp_path):
    plan = plan_campaign("g", [WorkPackage("WP-1")], project_root=tmp_path,
                         is_git=False)
    journal = CampaignJournal(tmp_path, plan.campaign_id, plan=plan)
    journal.ledger.elapsed_seconds = 7.0
    # Status is "pending": no in-flight time is added.
    assert journal.live_elapsed_seconds(now=1e12) == pytest.approx(7.0)


def test_status_payload_uses_live_elapsed(tmp_path, monkeypatch):
    plan = plan_campaign("g", [WorkPackage("WP-1")], project_root=tmp_path,
                         is_git=False)
    journal = CampaignJournal(tmp_path, plan.campaign_id, plan=plan)
    monkeypatch.setattr(journal, "live_elapsed_seconds", lambda now=None: 12.5)
    payload = cmd_campaign._campaign_status_payload(journal)
    assert payload["ledger"]["elapsed_seconds"] == pytest.approx(12.5)


def test_cockpit_budget_uses_live_elapsed(tmp_path, monkeypatch):
    from pedacito import campaign_cockpit as cockpit

    plan = plan_campaign("g", [WorkPackage("WP-1")], project_root=tmp_path,
                         is_git=False)
    journal = CampaignJournal(tmp_path, plan.campaign_id, plan=plan)
    journal.ledger.elapsed_seconds = 10.0
    journal.ledger.max_minutes = 1.0
    monkeypatch.setattr(journal, "live_elapsed_seconds", lambda now=None: 42.5)

    budget = cockpit._budget(journal)
    assert budget["elapsed_seconds"] == pytest.approx(42.5)
    assert budget["elapsed_pct"] == pytest.approx(round(42.5 / 60.0 * 100, 1))


# --------------------------------------------------------------------------- #
# F-11: repair-context prose is fenced from coverage mining
# --------------------------------------------------------------------------- #

def test_repair_context_is_fenced_from_coverage(tmp_path):
    from pedacito.verify import strip_handoff_context

    wp = WorkPackage(
        "WP-702",
        title="Wire the thing",
        description="Implement the core requirement clearly.",
        micro_facts={
            "_repair_context": (
                "CHECKPOINT DIFF\n--- a/x.py\n+++ b/x.py\n"
                "AUTOPSY\n"
                '{"category": "schema_rejection", "incomplete": true}'
            ),
        },
    )
    ctx = WPExecutionContext(wp=wp, root=tmp_path, ws=None)
    text = _wp_task_text(wp, ctx)

    # The repair prose is still present (the model acts on it) but fenced.
    assert "<!-- pedacito:handoff:start -->" in text
    assert "<!-- pedacito:handoff:end -->" in text
    assert "CHECKPOINT DIFF" in text
    assert "AUTOPSY" in text

    cleaned = strip_handoff_context(text)
    # Core requirements survive; review-packet prose is stripped.
    assert "Implement the core requirement clearly." in cleaned
    assert "CHECKPOINT DIFF" not in cleaned
    assert "AUTOPSY" not in cleaned
    assert "schema_rejection" not in cleaned
    assert "incomplete" not in cleaned

    # The original description is untouched.
    assert wp.description == "Implement the core requirement clearly."


# --------------------------------------------------------------------------- #
# F-14: `campaign plan` console output shows each WP's thinking level
# --------------------------------------------------------------------------- #

def test_campaign_plan_console_shows_thinking_level(tmp_path, monkeypatch,
                                                    capsys):
    import pedacito.campaign as campaign_mod

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(campaign_mod, "load_or_build_index",
                        lambda root, cfg=None: None)

    spec = tmp_path / "campaign.md"
    spec.write_text(
        "# Ship it\n\n"
        "## WP-1: First slice\n"
        "thinking: high\n"
        "files: a.py\n\n"
        "## WP-2: Second slice\n"
        "thinking: low\n"
        "files: b.py\n",
        encoding="utf-8")

    code, out, err = _run(
        capsys, ["campaign", "plan", "--spec", str(spec)])
    assert code == 0, err
    assert "thinking: high" in out
    assert "thinking: low" in out
