"""WP-9505 05a: measured controls and small-model completion verification.

Covers:
* the six measured controls (two-phase/interleaved strategy, retrieval, tool
  pruning, recovery, context budgeting, headroom) isolated one at a time;
* baseline/single/combination ordering, config preservation and policy gates
  (live-only promotion, repeatability, required 4B/9B 8K/16K coverage, no
  unrelated green test clearing a requirement);
* 4B wrapped-step completion, 9B result truth, compaction/prefix stability,
  single-GPU delegation, preserved good edits and repeated-action blockers.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import (  # noqa: E402
    config as config_mod,
    delegation_plan,
    interleaved,
    leases,
    loop,
    strategy_controls as sc,
    verify,
)
from pedacito.config import Config  # noqa: E402
from pedacito.context_manager import ContextManager  # noqa: E402
from pedacito.loop import repair as loop_repair  # noqa: E402
from pedacito.loop.types import WorkspaceRevision  # noqa: E402

from test_interleaved import (  # noqa: E402
    BASE_FILES,
    ScriptedTools,
    make_agent as make_interleaved_agent,
)
from test_v094_conditional_repair_completion import (  # noqa: E402
    NOOP,
    PALINDROME,
    PASSING_TESTS,
    ScriptedClient,
    _R05_GOAL,
    _project,
    _wrap_plan_step,
)
from pedacito.agent import Agent  # noqa: E402

ALL_CASES = sc.REQUIRED_ACCEPTANCE_CASES
TIERS = sc.DEFAULT_REQUIRED_TIERS
CONTEXTS = sc.DEFAULT_REQUIRED_CONTEXTS
REPEATS = 3


# --------------------------------------------------------------------------- #
# Registry / config isolation
# --------------------------------------------------------------------------- #

def test_control_registry_matches_config_defaults_and_opt_in_policy():
    cfg = Config()
    catalog = {item["control_id"]: item for item in sc.control_catalog()}
    assert set(catalog) == set(sc.CONTROL_IDS)
    assert {
        "execution_strategy", "adaptive_execution", "retrieval_dep_links",
        "dynamic_tool_pruning", "failure_recovery_v2",
        "context_budget_v2", "inference_headroom_v2",
    } <= set(catalog)
    for item in catalog.values():
        assert hasattr(cfg, item["config_key"])
    opt_ins = (
        "adaptive_execution", "retrieval_dep_links", "context_budget_v2",
        "failure_recovery_v2", "inference_headroom_v2",
    )
    for control_id in opt_ins:
        spec = sc.CONTROLS[control_id]
        assert spec.baseline is False and spec.treatment is True
        assert spec.default is False and spec.opt_in is True
        assert getattr(cfg, spec.config_key) is False
    # The existing default-on control stays on until live evidence rolls it back.
    pruning = sc.CONTROLS["dynamic_tool_pruning"]
    assert pruning.default is True and pruning.treatment_is_default is True
    assert cfg.dynamic_tool_pruning is True
    mode = sc.CONTROLS["execution_strategy"]
    assert mode.config_key == "execution_mode"
    assert (mode.baseline, mode.treatment, mode.default) == (
        "two_phase", "interleaved", "auto")
    assert config_mod.resolve_execution_mode(cfg) in ("two_phase", "interleaved")


def test_build_control_arms_orders_singles_before_the_combination():
    arms = sc.build_control_arms(
        ("retrieval_dep_links", "context_budget_v2"))
    assert [arm.arm_id for arm in arms] == [
        "baseline",
        "single:retrieval_dep_links",
        "single:context_budget_v2",
        "combination:retrieval_dep_links+context_budget_v2",
    ]
    assert [arm.kind for arm in arms] == [
        "baseline", "single", "single", "combination"]
    assert arms[1].controls == {"retrieval_dep_links": True}
    assert arms[2].controls == {"context_budget_v2": True}
    assert arms[3].controls == {
        "retrieval_dep_links": True, "context_budget_v2": True}


def test_apply_control_arm_isolates_one_change_and_preserves_unrelated_config():
    cfg = Config()
    cfg.temperature = 0.42
    cfg.profiles = {"local": {"model": "qwen3.5-4b",
                              "base_url": "http://127.0.0.1:11434/v1"}}
    cfg.sources = {"temperature": "config.toml", "custom": "keep"}
    cfg.retrieval_dep_links = True
    cfg.context_budget_v2 = True

    baseline = sc.apply_control_arm(cfg, "baseline")
    assert baseline is not cfg
    assert sc.snapshot_controls(baseline) == {
        "execution_strategy": "two_phase",
        "adaptive_execution": False,
        "retrieval_dep_links": False,
        "dynamic_tool_pruning": False,
        "failure_recovery_v2": False,
        "context_budget_v2": False,
        "inference_headroom_v2": False,
    }
    # Original config and unrelated fields are preserved untouched.
    assert sc.snapshot_controls(cfg)["retrieval_dep_links"] is True
    assert baseline.temperature == 0.42
    assert baseline.profiles == cfg.profiles
    assert baseline.sources["custom"] == "keep"
    assert baseline.sources["retrieval_dep_links"].startswith(
        "measured_control:baseline")

    single = sc.apply_control_arm(cfg, "single:retrieval_dep_links")
    assert sc.snapshot_controls(single)["retrieval_dep_links"] is True
    assert all(
        value == sc.CONTROLS[cid].baseline
        for cid, value in sc.snapshot_controls(single).items()
        if cid != "retrieval_dep_links")
    combo = sc.apply_control_arm(
        cfg, "combination:retrieval_dep_links+context_budget_v2")
    assert sc.snapshot_controls(combo)["retrieval_dep_links"] is True
    assert sc.snapshot_controls(combo)["context_budget_v2"] is True
    assert sc.snapshot_controls(combo)["inference_headroom_v2"] is False
    assert cfg.context_budget_v2 is True   # copy never mutates the caller

    interleaved_cfg = sc.apply_control_arm(cfg, "single:execution_strategy")
    assert interleaved_cfg.execution_mode == "interleaved"
    assert config_mod.resolve_execution_mode(interleaved_cfg) \
        == "interleaved"
    assert sc.snapshot_controls(interleaved_cfg)["execution_strategy"] \
        == "interleaved"
    assert all(
        value == sc.CONTROLS[cid].baseline
        for cid, value in sc.snapshot_controls(interleaved_cfg).items()
        if cid != "execution_strategy")

    with pytest.raises(ValueError, match="unknown measured control"):
        sc.apply_control_arm(cfg, "single:not_a_control")


def test_run_control_matrix_stamps_keys_and_contains_runner_errors():
    cfg = Config()
    cfg.temperature = 0.25

    def runner(arm_cfg, case_id, tier, context, repeat):
        assert arm_cfg.dynamic_tool_pruning is False   # baseline for this arm
        if case_id == "boom":
            raise RuntimeError("runner exploded")
        return {
            "case_id": "wrong",
            "completed": True,
            "requirements_met": True,
            "interventions": 0,
            "model_calls": 3,
            "completion_tokens": 90,
            "seconds": 1.0,
            "prefix_stable": True,
        }

    arms = sc.build_control_arms(
        ("retrieval_dep_links", "context_budget_v2"))
    report = sc.run_control_matrix(
        cfg, ("ok", "boom"), runner, arms=arms, tiers=("4B",),
        contexts=(8192,), repeats=1, backend=sc.SIMULATED_BACKEND)
    assert report["required_cases"] == ["ok", "boom"]
    assert cfg.temperature == 0.25
    assert sc.snapshot_controls(cfg)["retrieval_dep_links"] is False
    assert sc.snapshot_controls(cfg)["dynamic_tool_pruning"] is True
    # Each arm saw exactly its own isolated config.
    expected = {
        "baseline": (False, False, False),
        "single:retrieval_dep_links": (True, False, False),
        "single:context_budget_v2": (False, True, False),
        ("combination:retrieval_dep_links+context_budget_v2"):
            (True, True, False),
    }
    for arm in arms:
        rows = report["arms"][arm.arm_id]["results"]
        assert len(rows) == 2
        assert all(row["case_id"] in ("ok", "boom") for row in rows)
        assert report["arms"][arm.arm_id]["config"]["dynamic_tool_pruning"] \
            is False
        ok_row = next(row for row in rows if row["case_id"] == "ok")
        assert ok_row["case_id"] == "ok" and ok_row["tier"] == "4B"
        assert ok_row["context_tokens"] == 8192 and ok_row["repeat"] == 0
        err_row = next(row for row in rows if row["case_id"] == "boom")
        assert "runner_error" in err_row["error"]
    # Check runner config isolation through recorded report configs.
    for arm_id, flags in expected.items():
        config = report["arms"][arm_id]["config"]
        assert (
            config["retrieval_dep_links"],
            config["context_budget_v2"],
            config["dynamic_tool_pruning"],
        ) == flags


# --------------------------------------------------------------------------- #
# Report policy
# --------------------------------------------------------------------------- #

def _row(case_id: str, tier: str, context: int, repeat: int,
         **overrides) -> dict:
    row = {
        "case_id": case_id,
        "tier": tier,
        "context_tokens": context,
        "repeat": repeat,
        "completed": True,
        "requirements_met": True,
        "requirement_checks": [
            {"id": "required_outcome", "required": True, "met": True},
        ],
        "interventions": 0,
        "model_calls": 4,
        "completion_tokens": 160,
        "seconds": 2.0,
        "prefix_stable": True,
    }
    row.update(overrides)
    return row


def _build_report(
    *,
    backend: str = sc.LIVE_BACKEND,
    arms: dict[str, dict] | None = None,
    cases=ALL_CASES,
    tiers=TIERS,
    contexts=CONTEXTS,
    repeats: int = REPEATS,
) -> dict:
    """Build a complete matrix; arm rules map (case, tier, context, repeat)->kw."""
    rules = arms or {"baseline": {}, "single:retrieval_dep_links": {}}
    out_arms: dict[str, dict] = {}
    for arm_id, rule in rules.items():
        rows = []
        for tier in tiers:
            for context in contexts:
                for case_id in cases:
                    for repeat in range(repeats):
                        over = rule(case_id, tier, context, repeat) \
                            if callable(rule) else {}
                        rows.append(_row(case_id, tier, context, repeat,
                                         **over))
        out_arms[arm_id] = {"results": rows}
    return {
        "schema_version": sc.SCHEMA_VERSION,
        "backend": backend,
        "arms": out_arms,
    }


def _efficiency_rule(calls: int = 3):
    def rule(case_id, tier, context, repeat):
        return {"model_calls": calls}
    return rule


def _fail_case_rule(fail_case: str, *, ok_case_all: bool = False):
    def rule(case_id, tier, context, repeat):
        if case_id == fail_case and not ok_case_all:
            return {"completed": False, "requirements_met": False}
        if ok_case_all and case_id == fail_case:
            return {}
        return {}
    return rule


def test_simulated_evidence_never_promotes_or_rolls_back_defaults():
    arms = {
        "baseline": _efficiency_rule(4),
        "single:retrieval_dep_links": _efficiency_rule(3),
        "single:context_budget_v2": _efficiency_rule(3),
        "combination:retrieval_dep_links+context_budget_v2":
            _efficiency_rule(3),
    }
    report = _build_report(backend=sc.SIMULATED_BACKEND, arms=arms)
    decision = sc.evaluate_control_report(report)
    assert decision.evidence_ok is False
    for control in decision.controls:
        assert control.status == "inconclusive"
        if control.control_id == "dynamic_tool_pruning":
            assert control.action == "keep_default"
        else:
            assert control.action == "retain_opt_in"
    assert decision.promote == () and decision.roll_back == ()
    assert decision.combinations[0].action == "do_not_adopt"

    allowed = sc.evaluate_control_report(
        report, allow_simulated_evidence=True)
    assert allowed.evidence_ok is True
    assert set(allowed.promote) == {
        "retrieval_dep_links", "context_budget_v2"}
    assert "dynamic_tool_pruning" in allowed.keep_default
    assert allowed.combinations[0].action == "adopt_combination"


def test_per_change_promotion_and_missing_isolated_arms_block_combination():
    arms = {
        "baseline": _efficiency_rule(4),
        "single:retrieval_dep_links": _efficiency_rule(3),
        "single:context_budget_v2": _efficiency_rule(4),
        "combination:retrieval_dep_links+context_budget_v2":
            _efficiency_rule(2),
    }
    report = _build_report(arms=arms)
    decision = sc.evaluate_control_report(report)
    by_id = decision.controls_by_id
    assert by_id["retrieval_dep_links"].status == "effective"
    assert by_id["retrieval_dep_links"].action == "promote_default"
    assert by_id["context_budget_v2"].status == "ineffective"
    assert by_id["context_budget_v2"].action == "retain_opt_in"
    combo = decision.combinations_by_id[
        "combination:retrieval_dep_links+context_budget_v2"]
    assert combo.status == "rejected"
    assert combo.action == "do_not_adopt"
    assert any(
        c.name == "isolated_changes_verified" and not c.passed
        for c in combo.criteria)

    # A combination with no isolated arms can never be adopted.
    only_combo = _build_report(arms={
        "baseline": _efficiency_rule(4),
        "combination:retrieval_dep_links+context_budget_v2":
            _efficiency_rule(2),
    })
    rejected = sc.evaluate_control_report(only_combo)
    assert rejected.combinations[0].action == "do_not_adopt"
    assert rejected.promote == ()
    assert all(c.action in ("retain_opt_in", "keep_default")
               for c in rejected.controls)


def test_combination_is_adopted_only_when_every_component_single_is_effective():
    arms = {
        "baseline": _efficiency_rule(4),
        "single:retrieval_dep_links": _efficiency_rule(3),
        "single:context_budget_v2": _efficiency_rule(3),
        "combination:retrieval_dep_links+context_budget_v2":
            _efficiency_rule(2),
    }
    report = _build_report(arms=arms)
    decision = sc.evaluate_control_report(report)
    combo = decision.combinations_by_id[
        "combination:retrieval_dep_links+context_budget_v2"]
    assert decision.controls_by_id["retrieval_dep_links"].action \
        == "promote_default"
    assert decision.controls_by_id["context_budget_v2"].action \
        == "promote_default"
    assert combo.status == "effective"
    assert combo.action == "adopt_combination"

    # A combination that loses a case relative to an effective single loses.
    def combo_rule(case_id, tier, context, repeat):
        if case_id == "multi_file_edit" and tier == "4B":
            return {"model_calls": 2, "completed": False,
                    "requirements_met": False}
        return {"model_calls": 2}
    regressed = _build_report(arms={**arms,
        "combination:retrieval_dep_links+context_budget_v2": combo_rule})
    decision2 = sc.evaluate_control_report(regressed)
    combo2 = decision2.combinations_by_id[
        "combination:retrieval_dep_links+context_budget_v2"]
    assert combo2.action == "do_not_adopt"
    # A combination with only one passing single and one missing single is
    # rejected even if its own aggregate improvement is large.
    partial = _build_report(arms={
        "baseline": _efficiency_rule(4),
        "single:retrieval_dep_links": _efficiency_rule(3),
        "combination:retrieval_dep_links+context_budget_v2":
            _efficiency_rule(2),
    })
    partial_combo = sc.evaluate_control_report(partial).combinations[0]
    assert partial_combo.action == "do_not_adopt"
    assert any(c.name == "isolated_changes_verified" and not c.passed
               for c in partial_combo.criteria)


def test_default_on_tool_pruning_rolls_back_only_on_measured_live_ineffectiveness():
    def decision_for(rule, backend=sc.LIVE_BACKEND):
        report = _build_report(backend=backend, arms={
            "baseline": _efficiency_rule(4),
            "single:dynamic_tool_pruning": rule,
        })
        return sc.evaluate_control_report(report).controls_by_id[
            "dynamic_tool_pruning"]

    ineffective = decision_for(_efficiency_rule(4))
    assert ineffective.status == "ineffective"
    assert ineffective.action == "roll_back"

    effective = decision_for(_efficiency_rule(3))
    assert effective.status == "effective"
    assert effective.action == "keep_default"

    def regression(case_id, tier, context, repeat):
        if case_id == "9b_result_truth":
            return {"completed": False, "requirements_met": False}
        return {"model_calls": 3}
    regressed = decision_for(regression)
    assert regressed.status == "regressed"
    assert regressed.action == "roll_back"

    # Simulated evidence never rolls back the existing default.
    simulated = decision_for(_efficiency_rule(4), backend=sc.SIMULATED_BACKEND)
    assert simulated.status == "inconclusive"
    assert simulated.action == "keep_default"


def test_report_requires_8k_16k_4b_9b_coverage_and_paired_repeats():
    arms = {
        "baseline": _efficiency_rule(4),
        "single:retrieval_dep_links": _efficiency_rule(3),
    }
    missing_16k = _build_report(arms=arms, contexts=(8192,))
    d1 = sc.evaluate_control_report(missing_16k)
    c1 = d1.controls_by_id["retrieval_dep_links"]
    assert c1.status == "inconclusive" and c1.action == "retain_opt_in"
    assert any(not c.passed and c.name == "coverage" for c in c1.criteria)

    missing_9b = _build_report(arms=arms, tiers=("4B",))
    d2 = sc.evaluate_control_report(missing_9b)
    assert d2.controls_by_id["retrieval_dep_links"].status == "inconclusive"

    short = _build_report(arms=arms, repeats=2)
    d3 = sc.evaluate_control_report(short)
    c3 = d3.controls_by_id["retrieval_dep_links"]
    assert c3.status == "inconclusive"
    assert any(not c.passed and c.name in ("coverage", "paired_repeats")
               for c in c3.criteria)


def test_quality_intervention_and_efficiency_regressions_block_promotion():
    def quality_reg(case_id, tier, context, repeat):
        if case_id == "stale_test_detection":
            return {"completed": False, "requirements_met": False}
        return {"model_calls": 3}

    report = _build_report(arms={
        "baseline": _efficiency_rule(4),
        "single:retrieval_dep_links": quality_reg,
    })
    control = sc.evaluate_control_report(report).controls_by_id[
        "retrieval_dep_links"]
    assert control.status == "regressed"
    assert control.action == "retain_opt_in"
    assert not control.criteria_by_name["no_quality_regression"].passed

    def interventions(case_id, tier, context, repeat):
        return {"model_calls": 2, "interventions": 1}
    report2 = _build_report(arms={
        "baseline": _efficiency_rule(4),
        "single:retrieval_dep_links": interventions,
    })
    control2 = sc.evaluate_control_report(report2).controls_by_id[
        "retrieval_dep_links"]
    assert control2.status == "regressed"
    assert not control2.criteria_by_name["no_extra_interventions"].passed

    # Faster on average but slower in one paired repeat is not repeatable.
    def uneven(case_id, tier, context, repeat):
        if case_id == "multi_file_edit" and repeat == 1:
            return {"model_calls": 5}
        return {"model_calls": 3}
    report3 = _build_report(arms={
        "baseline": _efficiency_rule(4),
        "single:retrieval_dep_links": uneven,
    })
    control3 = sc.evaluate_control_report(report3).controls_by_id[
        "retrieval_dep_links"]
    assert control3.status == "ineffective"
    assert not control3.criteria_by_name["repeatable_improvement"].passed


def test_unrelated_green_test_cannot_clear_a_requirement():
    def green_only(case_id, tier, context, repeat):
        if case_id == "false_completion_rejection":
            return {"completed": True, "tests_ok": True,
                    "requirements_met": False,
                    "requirement_checks": []}
        return {"model_calls": 4}

    baseline = _build_report(arms={
        "baseline": _efficiency_rule(4),
    })["arms"]["baseline"]["results"]
    # Baseline fails the required case; candidate claims green tests only.
    for row in baseline:
        if row["case_id"] == "false_completion_rejection":
            row.update({"completed": False, "requirements_met": False})
    report = _build_report(arms={
        "baseline": _efficiency_rule(4),
        "single:retrieval_dep_links": green_only,
    })
    report["arms"]["baseline"]["results"] = baseline
    control = sc.evaluate_control_report(report).controls_by_id[
        "retrieval_dep_links"]
    assert control.status in ("ineffective", "regressed")
    assert control.action == "retain_opt_in"

    # A row whose only "met" requirement check is explicitly unrelated also
    # fails even when requirements_met/test flags look green.
    def unrelated_checks(case_id, tier, context, repeat):
        if case_id == "false_completion_rejection":
            return {
                "completed": True,
                "requirements_met": True,
                "requirement_checks": [
                    {"id": "unrelated_suite", "required": True,
                     "related": False, "met": True},
                ],
            }
        return {"model_calls": 4}
    report2 = _build_report(arms={
        "baseline": _efficiency_rule(4),
        "single:retrieval_dep_links": unrelated_checks,
    })
    report2["arms"]["baseline"]["results"] = baseline
    control2 = sc.evaluate_control_report(report2).controls_by_id[
        "retrieval_dep_links"]
    assert control2.action == "retain_opt_in"
    assert not control2.criteria_by_name["no_quality_regression"].passed \
        or not control2.criteria_by_name["repeatable_improvement"].passed


def test_default_control_policy_handles_missing_and_corrupt_evidence(
        tmp_path):
    missing = sc.default_control_policy(evidence_path=tmp_path / "nope.json")
    assert missing.evidence_ok is False
    assert missing.promote == () and missing.roll_back == ()
    assert all(c.status == "inconclusive" for c in missing.controls)
    assert missing.controls_by_id["retrieval_dep_links"].action \
        == "retain_opt_in"
    assert missing.controls_by_id["dynamic_tool_pruning"].action \
        == "keep_default"

    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    corrupt = sc.default_control_policy(evidence_path=bad)
    assert corrupt.to_dict()["roll_back"] == []

    good = tmp_path / "report.json"
    good.write_text(json.dumps(_build_report(arms={
        "baseline": _efficiency_rule(4),
        "single:retrieval_dep_links": _efficiency_rule(3),
    })), encoding="utf-8")
    loaded = sc.default_control_policy(evidence_path=good)
    assert loaded.promote == ("retrieval_dep_links",)


# --------------------------------------------------------------------------- #
# Acceptance scenarios on the real product paths
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("model,tier", [
    ("Qwen3.5-4B-3D-Coder-Q8_0", "4B"),
    ("Qwopus3.5-9B-Coder-GGUF-Q6_K", "9B"),
])
def test_wrapped_step_completion_4b_and_9b_result_truth(
        tmp_path, model, tier):
    root, idx, cfg = _project(
        tmp_path / tier,
        {"palindrome.py": PALINDROME,
         "test_palindrome.py": PASSING_TESTS})
    cfg.model = model
    sc.apply_control_arm(cfg, "baseline", copy_config=False)
    step = _wrap_plan_step(
        _R05_GOAL,
        "fix any failures until all tests pass",
        extra=("CONTEXT FROM PRIOR INVESTIGATION\n\n"
               "### Create palindrome.py\nFILES CHANGED:\n- palindrome.py\n"))
    client = ScriptedClient(
        [{"action": "run_test", "target": "test_palindrome.py"},
         {"action": "read", "file": "test_palindrome.py",
          "start": 1, "end": 20},
         {"action": "read", "file": "palindrome.py", "start": 1, "end": 10},
         {"action": "done"}],
        [NOOP],
    )
    agent = Agent(idx, client, cfg)
    tr = loop.run_task(root, cfg, client, agent, idx, step, apply=True)
    assert tr.tests_ok is True
    assert tr.unaccepted == []
    assert agent.requirements.outstanding_obligations() == []
    truth = loop_repair.two_phase_result_truth(
        tracker=agent.requirements, results=tr.results, tests_ok=tr.tests_ok)
    assert truth["status"] == "complete" and truth["ok"] is True
    assert (root / "palindrome.py").read_text(encoding="utf-8") == PALINDROME


def test_9b_false_completion_does_not_clear_wrapped_requirement(tmp_path):
    root, idx, cfg = _project(
        tmp_path / "truth",
        {"calc.py": "def add(a, b):\n    return a - b\n",
         "test_calc.py": ("from calc import add\n\n"
                          "def test_add():\n    assert add(2, 3) == 5\n")})
    cfg.model = "Qwopus3.5-9B-Coder-GGUF-Q6_K"
    sc.apply_control_arm(cfg, "baseline", copy_config=False)
    current = "Update calc.py so add returns a + b"
    step = _wrap_plan_step("Keep the public add(a, b) signature.", current)
    client = ScriptedClient(
        [{"action": "read", "file": "calc.py", "start": 1, "end": 2},
         {"action": "done"}],
        ["Fixed and all tests pass."],
    )
    agent = Agent(idx, client, cfg)
    tr = loop.run_task(root, cfg, client, agent, idx, step, apply=True)
    assert agent.requirements.outstanding_obligations()
    # Even an unrelated green test flag cannot mark the unmet edit complete.
    truth = loop_repair.two_phase_result_truth(
        tracker=agent.requirements, results=tr.results, tests_ok=True)
    assert truth["ok"] is False and truth["status"] != "complete"
    assert truth["outstanding_count"] >= 1
    assert "return a - b" in (root / "calc.py").read_text(encoding="utf-8")


def test_compaction_prefix_stability_is_preserved_under_measured_controls():
    messages = [
        {"role": "system", "content": "Stable system prompt\nRules: offline."},
        {"role": "user", "content": "Fix bug in module.py"},
    ]
    for turn in range(6):
        messages.extend([
            {"role": "assistant",
             "content": f'{{"action":"read","step":{turn}}}'},
            {"role": "user",
             "content": f"RESULT {turn}:\n" + ("code line\n" * 60)},
        ])
    tools = [{"type": "function",
              "function": {"name": "read",
                           "parameters": {"type": "object"}}}]
    cfg = Config()
    baseline = sc.apply_control_arm(cfg, "baseline")
    single = sc.apply_control_arm(cfg, "single:context_budget_v2")
    base_cm, single_cm = ContextManager(baseline), ContextManager(single)
    base_sha = base_cm.prefix_sha256(messages, tools=tools)
    assert single_cm.prefix_sha256(messages, tools=tools) == base_sha

    for cm in (base_cm, single_cm):
        for mode in ("fold_middle", "eocc"):
            copy_msgs = [dict(m) for m in messages]
            res = cm.compact(copy_msgs, mode=mode, keep_pairs=2,
                             max_chars=800,
                             anchors={"user_goal": "Fix bug"})
            assert res.prefix_preserved is True
            assert cm.prefix_sha256(copy_msgs, tools=tools) == base_sha


def test_interleaved_compaction_keeps_system_and_user_prefix_byte_stable(
        tmp_path):
    big = "\n".join(f"line {i:03d} " + "x" * 40 for i in range(1, 400)) + "\n"
    reads = [[("read", {"file": "big.txt", "start_line": 1 + 30 * i,
                        "end_line": 30 + 30 * i})] for i in range(10)]
    for offset, arm in enumerate((
            "baseline", "single:context_budget_v2",
            "single:retrieval_dep_links")):
        cfg = sc.apply_control_arm(Config(), arm)
        cfg.log_events = False
        cfg.log_sessions = False
        cfg.backup = False
        client = ScriptedTools(reads + [[("finish", {"summary": "s"})]])
        files = dict(BASE_FILES, **{"big.txt": big})
        root, agent = make_interleaved_agent(
            tmp_path / f"case{offset}", client, files=files, cfg=cfg,
            context_tokens=2600, reserve_tokens=200,
            max_no_progress_steps=0, max_total_model_calls=50)
        res = interleaved.run_interleaved(agent, "inspect big.txt",
                                          apply=False)
        assert res.ok and res.folds >= 1
        first_msgs, _ = client.requests[0]
        sys0, user0 = first_msgs[0], first_msgs[1]
        for msgs, _tools in client.requests:
            assert msgs[0] == sys0 and msgs[1] == user0
        assert res.changed_files == []


def test_single_gpu_delegation_serializes_and_retains_baseline():
    cfg = Config()
    cfg.base_url = "http://127.0.0.1:11434/v1"
    cfg.model = "Qwen3-9B"
    cfg.profiles = {
        "qwen9": {"base_url": "http://127.0.0.1:11434/v1",
                  "model": "Qwen3-9B"},
    }
    workers = [
        {"worker_id": "w1", "profile": "qwen9", "role": "explore",
         "base_url": "http://127.0.0.1:11434/v1", "model": "Qwen3-9B"},
        {"worker_id": "w2", "profile": "qwen9", "role": "verifier",
         "base_url": "http://127.0.0.1:11434/v1", "model": "Qwen3-9B"},
    ]
    capacity = delegation_plan.detect_hardware_capacity(cfg, workers=workers)
    assert capacity.can_parallel is False
    assert capacity.max_lanes == 1
    assert "single GPU" in capacity.parallel_reason
    decision = delegation_plan.plan_hardware_schedule(
        cfg, workers, capacity=capacity)
    assert decision.mode == "sequential_reuse"
    assert decision.parallel is False
    assert len(decision.lanes) == 1
    assert set(decision.lanes[0]) == {"w1", "w2"}
    parallel = decision.option("parallel_independent")
    assert parallel is None or not parallel.allowed

    # Without live paired hardware evidence delegation stays at baseline.
    policy = delegation_plan.evaluate_delegation_default_policy(
        {"backend": "simulated",
         "hardware": {"modes": [{"mode": "sequential_reuse",
                                 "status": "tested"}]}})
    assert policy.enabled is False and policy.mode == "baseline"
    assert not policy.criteria_by_name["hardware_evidence"].passed


def test_repeated_actions_stop_with_blocker_and_preserve_good_edit(
        tmp_path, monkeypatch):
    leases.reset_default_lease_manager()
    try:
        client = ScriptedTools([
            [("read", {"file": "pricing.py", "start_line": 1,
                       "end_line": 4})],
            [("edit_file", {
                "file": "pricing.py",
                "search": ("    if quantity > 10:\n        return 0.1"),
                "replace": ("    if quantity >= 10:\n        return 0.2")})],
            [("grep", {"pattern": "nothing_changes"})],
            [("grep", {"pattern": "nothing_changes"})],
            [("grep", {"pattern": "nothing_changes"})],
            [("grep", {"pattern": "nothing_changes"})],
        ], loop_last=True)
        root, agent = make_interleaved_agent(
            tmp_path, client, max_total_model_calls=20,
            max_no_progress_steps=2, max_task_seconds=30)
        res = interleaved.run_interleaved(
            agent, "fix the bulk discount threshold", apply=True)
        assert res.ok is False
        assert res.stop_reason == "max_no_progress_steps"
        assert "max_no_progress_steps" in (res.error or "")
        # The already-good edit is preserved on disk, not rolled back.
        text = (root / "pricing.py").read_text(encoding="utf-8")
        assert "if quantity >= 10:" in text and "return 0.2" in text
        assert "pricing.py" in res.changed_files
        assert res.edit_results
    finally:
        leases.reset_default_lease_manager()


def test_good_edit_and_unsatisfied_requirement_truth_stay_separate(tmp_path):
    tracker = verify.RequirementTracker(
        "Update pricing.py and update billing.py")
    revision = WorkspaceRevision(index_generation=1,
                                 git_head="abc123", mutation_seq=1)
    tracker.observe_edit(file="pricing.py", workspace_revision=revision)
    # Only pricing.py landed; billing.py is still outstanding. Green tests
    # cannot substitute for the missing accepted edit.
    rows = [{"file": "pricing.py", "ok": True}]
    truth = loop_repair.two_phase_result_truth(
        tracker=tracker, results=rows, tests_ok=True)
    assert truth["ok"] is False
    assert truth["status"] == loop_repair.TWO_PHASE_STATUS_OUTSTANDING
    assert truth["outstanding_count"] >= 1
