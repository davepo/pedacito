"""R-202 regression tests for the campaign dogfood fixes (B2, B6, B7).

Deterministic, offline coverage for the three defects fixed in Repair Work
Package R-202:

* B2: a file-scoped campaign WP must not be failed (or burn repair attempts)
  by a *cross-WP* stale reference -- a definition it removed/renamed that is
  still referenced by a file owned by a later WP. Such findings are downgraded
  to handoff notes; only *intra-WP* stale references stay hard errors.
* B6: ``campaign plan --spec`` normalises ``deps: none`` / ``-`` / ``n/a`` /
  ``null`` / ``[]`` (and empty) to "no dependencies" instead of rejecting the
  plan with an unknown-dependency DAG error.
* B7: pausing a campaign (or loading a paused journal) demotes any WP stuck in
  ``running`` to ``paused`` (or ``pending`` without partial progress), keeping
  its checkpoint id, so ``campaign status`` / ``/api/campaign/detail`` are
  accurate and resume is deterministic.
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from pedacito import campaign_cockpit as cockpit  # noqa: E402
from pedacito.campaign import (  # noqa: E402
    WorkPackage,
    WPExecutionContext,
    _normalise_deps,
    _stale_ref_files,
    build_agent_wp_executor,
    classify_stale_refs,
    parse_spec,
    plan_campaign,
)
from pedacito.campaign_journal import (  # noqa: E402
    CampaignJournal,
    demote_running_wps,
    load_campaign_journal,
    prepare_resume,
)
from pedacito.config import Config  # noqa: E402


def _plan(root, *wp_ids):
    wps = [WorkPackage(wid, target_files=[f"{wid.lower()}.py"])
           for wid in wp_ids]
    return plan_campaign("g", wps, project_root=root, is_git=False)


# --------------------------------------------------------------------------- #
# B2: scoped stale-reference handling
# --------------------------------------------------------------------------- #

def test_stale_ref_files_parses_referencing_locations():
    message = (
        "`calculatePingExpansion` is defined in the original but not in the "
        "edited file, and is still referenced at src/main.js:2, "
        "src/other.js:7; update those references in the same answer (or keep "
        "the definition)")
    assert _stale_ref_files(message) == ["src/main.js", "src/other.js"]
    assert _stale_ref_files("no stale clause here") == []


def test_classify_stale_refs_cross_wp_is_downgraded():
    wp = WorkPackage(
        "WP-1", target_files=["src/sonar.js", "src/world.js",
                              "tests/sonar.test.js"])
    finding = SimpleNamespace(
        kind="stale", severity="error", file="src/sonar.js",
        message=("`calculatePingExpansion` is defined in the original but not "
                 "in the edited file, and is still referenced at src/main.js:2;"
                 " update those references in the same answer"))
    intra, cross, notes = classify_stale_refs([finding], wp)
    assert intra == [] and cross == [finding]
    assert notes and notes[0].startswith("src/sonar.js:")
    assert "src/main.js" in notes[0]


def test_classify_stale_refs_intra_wp_stays_hard_error():
    wp = WorkPackage(
        "WP-1", target_files=["src/sonar.js", "src/world.js",
                              "tests/sonar.test.js"])
    finding = SimpleNamespace(
        kind="stale", severity="error", file="src/sonar.js",
        message=("`ping` is defined in the original but not in the edited "
                 "file, and is still referenced at src/world.js:10; update "
                 "those references in the same answer"))
    intra, cross, notes = classify_stale_refs([finding], wp)
    assert intra == [finding] and cross == [] and notes == []


def test_classify_stale_refs_unknown_scope_is_conservative():
    wp = WorkPackage("WP-1", target_files=["src/sonar.js"])
    finding = SimpleNamespace(kind="stale", severity="error",
                              file="src/sonar.js",
                              message="a stale ref with no locations")
    intra, cross, notes = classify_stale_refs([finding], wp)
    assert intra == [finding] and cross == [] and notes == []


def test_classify_stale_refs_ignores_non_stale_findings():
    wp = WorkPackage("WP-1", target_files=["src/sonar.js"])
    finding = SimpleNamespace(kind="placeholder", severity="error",
                              file="src/sonar.js", message="TODO")
    assert classify_stale_refs([finding], wp) == ([], [], [])


def _make_tr(findings, changed=("src/sonar.js",)):
    from pedacito.loop import types as loop_types

    return loop_types.TaskResult(
        results=[], reply="edited", applied=True, changed=list(changed),
        idx=None, stats={"prompt_tokens": 5, "completion_tokens": 5},
        findings=list(findings))


def _run_executor(tmp_path, monkeypatch, wp, tr):
    from pedacito import agent as agent_mod
    from pedacito import llm as llm_mod
    from pedacito.loop import orchestrator as loop_mod

    ctx = WPExecutionContext(wp=wp, root=tmp_path, ws=None, index=object())
    monkeypatch.setattr(loop_mod, "run_task", lambda *a, **k: tr)
    monkeypatch.setattr(llm_mod, "LLMClient", lambda cfg: object())
    monkeypatch.setattr(agent_mod, "Agent", lambda idx, client, cfg: object())
    return build_agent_wp_executor(Config())(wp, ctx)


def test_executor_cross_wp_stale_ref_applies_and_records_handoff(
        tmp_path, monkeypatch):
    from pedacito.verify import Finding

    wp = WorkPackage("WP-1", title="update exports",
                     target_files=["src/sonar.js", "src/world.js",
                                   "tests/sonar.test.js"])
    cross = Finding(
        "stale", "error", "src/sonar.js",
        "`calculatePingExpansion` is defined in the original but not in the "
        "edited file, and is still referenced at src/main.js:2; update those "
        "references in the same answer (or keep the definition)")
    out = _run_executor(tmp_path, monkeypatch, wp, _make_tr([cross]))
    # The cross-WP stale ref does not fail the package, and is recorded as a
    # handoff note for the downstream WP that owns src/main.js.
    assert out["ok"] is True
    assert out["changed_files"] == ["src/sonar.js"]
    notes = (wp.micro_facts or {}).get("_cross_wp_stale_refs") or []
    assert len(notes) == 1 and "src/main.js" in notes[0]


def test_executor_intra_wp_stale_ref_fails_the_package(tmp_path, monkeypatch):
    from pedacito.verify import Finding

    wp = WorkPackage("WP-1", title="update exports",
                     target_files=["src/sonar.js", "src/world.js",
                                   "tests/sonar.test.js"])
    intra = Finding(
        "stale", "error", "src/sonar.js",
        "`ping` is defined in the original but not in the edited file, and is "
        "still referenced at src/world.js:10; update those references in the "
        "same answer (or keep the definition)")
    out = _run_executor(tmp_path, monkeypatch, wp, _make_tr([intra]))
    assert out["ok"] is False
    assert "stale references within this work package" in out["error"]
    assert not (wp.micro_facts or {}).get("_cross_wp_stale_refs")


# --------------------------------------------------------------------------- #
# B6: `deps: none` (and friends) normalise to no dependencies
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("value", ["none", "-", "n/a", "null", "[]", "",
                                   "NONE", "None", "N/A"])
def test_normalise_deps_drops_sentinels(value):
    assert _normalise_deps([value]) == []
    assert _normalise_deps(value) == []


def test_normalise_deps_keeps_real_ids():
    assert _normalise_deps(["WP-2", "none", "WP-3"]) == ["WP-2", "WP-3"]
    assert _normalise_deps("WP-2, WP-3") == ["WP-2", "WP-3"]
    assert _normalise_deps(["WP-2", "WP-2"]) == ["WP-2"]


def test_parse_spec_deps_none_is_empty():
    goal, wps = parse_spec(
        "# Ship it\n\n"
        "## WP-1: First slice\n"
        "deps: none\n"
        "files: a.py\n\n"
        "## WP-2: Second slice\n"
        "deps: WP-1\n"
        "files: b.py\n")
    by_id = {w["wp_id"]: w for w in wps}
    assert by_id["WP-1"]["dependencies"] == []
    assert by_id["WP-2"]["dependencies"] == ["WP-1"]


def test_plan_campaign_spec_deps_none_plans_cleanly(tmp_path):
    plan = plan_campaign(
        "",
        [],
        project_root=tmp_path,
        is_git=False,
        spec_text=(
            "# Ship it\n\n"
            "## WP-1: First slice\n"
            "deps: n/a\n"
            "files: a.py\n\n"
            "## WP-2: Second slice\n"
            "deps: -\n"
            "files: b.py\n"),
    )
    by_id = {wp.wp_id: wp for wp in plan.work_packages}
    assert by_id["WP-1"].dependencies == []
    assert by_id["WP-2"].dependencies == []


def test_workpackage_from_dict_normalises_deps():
    wp = WorkPackage.from_dict({"wp_id": "WP-1", "dependencies": ["none"]})
    assert wp.dependencies == []
    wp2 = WorkPackage.from_dict(
        {"wp_id": "WP-2", "deps": "WP-1, none, n/a"})
    assert wp2.dependencies == ["WP-1"]


# --------------------------------------------------------------------------- #
# B7: pausing demotes stuck `running` work packages
# --------------------------------------------------------------------------- #

def test_demote_running_wps_keeps_checkpoint(tmp_path):
    plan = _plan(tmp_path, "WP-1")
    journal = CampaignJournal(tmp_path, plan.campaign_id, plan=plan)
    wp = plan.work_packages[0]
    wp.status = "running"
    wp.checkpoint_id = "cp_green"
    journal.record_wp(wp)

    assert demote_running_wps(journal) == ["WP-1"]
    assert wp.status == "paused"
    assert wp.checkpoint_id == "cp_green"
    assert journal.wp_records["WP-1"]["status"] == "paused"
    assert journal.wp_records["WP-1"]["checkpoint_id"] == "cp_green"


def test_demote_running_wps_without_progress_becomes_pending(tmp_path):
    plan = _plan(tmp_path, "WP-1")
    journal = CampaignJournal(tmp_path, plan.campaign_id, plan=plan)
    wp = plan.work_packages[0]
    wp.status = "running"
    wp.checkpoint_id = None
    journal.record_wp(wp)

    assert demote_running_wps(journal) == ["WP-1"]
    assert wp.status == "pending"
    assert journal.wp_records["WP-1"]["status"] == "pending"


def test_pause_campaign_demotes_and_persists_running_wp(tmp_path):
    plan = _plan(tmp_path, "WP-1")
    journal = CampaignJournal(tmp_path, plan.campaign_id, plan=plan)
    journal.status = "running"
    wp = plan.work_packages[0]
    wp.status = "running"
    wp.checkpoint_id = "cp_green"
    journal.record_wp(wp)
    journal.save()

    result = cockpit.pause_campaign(tmp_path, plan.campaign_id)
    assert result["status"] == "paused"

    loaded = load_campaign_journal(tmp_path, plan.campaign_id)
    assert loaded.status == "paused"
    assert loaded.plan.work_packages[0].status == "paused"
    assert loaded.plan.work_packages[0].checkpoint_id == "cp_green"
    assert loaded.wp_records["WP-1"]["status"] == "paused"


def test_load_paused_journal_demotes_stuck_running_wp(tmp_path):
    plan = _plan(tmp_path, "WP-1")
    journal = CampaignJournal(tmp_path, plan.campaign_id, plan=plan)
    journal.status = "paused"
    wp = plan.work_packages[0]
    wp.status = "running"
    wp.checkpoint_id = "cp_green"
    journal.record_wp(wp)
    journal.save()

    loaded = load_campaign_journal(tmp_path, plan.campaign_id)
    assert loaded.status == "paused"
    # In-memory demotion: the WP no longer reports "running".
    assert loaded.plan.work_packages[0].status == "paused"
    assert loaded.plan.work_packages[0].checkpoint_id == "cp_green"
    assert loaded.wp_records["WP-1"]["status"] == "paused"


def test_load_running_journal_leaves_running_wp_alone(tmp_path):
    plan = _plan(tmp_path, "WP-1")
    journal = CampaignJournal(tmp_path, plan.campaign_id, plan=plan)
    journal.status = "running"
    wp = plan.work_packages[0]
    wp.status = "running"
    wp.checkpoint_id = "cp_green"
    journal.record_wp(wp)
    journal.save()

    loaded = load_campaign_journal(tmp_path, plan.campaign_id)
    # A running campaign keeps its in-flight WP; only a paused campaign demotes.
    assert loaded.plan.work_packages[0].status == "running"


def test_prepare_resume_recovers_a_paused_wp(tmp_path):
    plan = _plan(tmp_path, "WP-1")
    journal = CampaignJournal(tmp_path, plan.campaign_id, plan=plan)
    journal.status = "paused"
    wp = plan.work_packages[0]
    wp.status = "paused"
    wp.checkpoint_id = "cp_green"
    journal.record_wp(wp)
    journal.save()

    loaded = load_campaign_journal(tmp_path, plan.campaign_id)
    result = prepare_resume(loaded)
    assert result["resumed"] == ["WP-1"]
    assert result["rolled_back"] == []
    assert loaded.plan.work_packages[0].status == "pending"
    assert loaded.plan.work_packages[0].checkpoint_id == "cp_green"
