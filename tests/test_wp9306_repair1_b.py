"""WP-9306 Repair 1 (workstream B): regressions for the independent
acceptance gate FAIL @ 1986e6872fb25ae71d3d59dc77781145e0be142d
(gates/WP-9306-gate1.md).

One regression per benchmark/subagent/CLI-owned finding:

* WP9306-F01 (Critical): a single non-simulated unrelated trial must never
  flip ``simulated_evidence`` to False nor enable adoption while the
  adoption comparators stay simulated; ``evaluate_adoption`` fails closed
  unless every matched hosted-only baseline/candidate trial is measured
  (``simulated is False`` and ``evidence == "measured"``).
* WP9306-F02 (High): integrity rejections -- missing grader hash when the
  manifest expects one, ungraded ``verification=verified`` roots, duplicate
  ``root_id`` within the same task/condition across repetitions, and
  per-trial ``candidate_sha`` mismatch against the manifest.
* WP9306-F08 (Medium): a fan-out refusal must never consume a child budget
  slot (``children_spawned`` unchanged); a refused child admission releases
  the fan-out slot it acquired.
* WP9306 Repair 1 follow-up (F08 family, authorized): the same admission
  ordering in ``pedacito/tools/execution.py`` -- both the parallel runner
  path and the direct single-child dispatch path acquire fan-out admission
  BEFORE child admission, and every refused spawn releases acquired slots.
* WP9306-F10 (Medium): ``models show --offline`` reports economy settings
  from BOTH ``cfg.economy_settings`` and the profile-level
  ``[profiles.NAME.economy]`` table, handling validation errors safely.

Offline only: no network, no paid probes, no model calls.
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import economy_benchmark as eb
from pedacito import index as index_mod
from pedacito import subagent
from pedacito.config import Config
from pedacito.session_ctx import (EconomyExecutionLimits,
                                  EconomyExecutionState)
from pedacito.tools import execution as exec_tools
from pedacito.tools import navigation as nav

CALIBRATED = {"revision": "v1", "samples": 10}


def _manifest(**kw):
    kw.setdefault("candidate_sha", "cand-sha-1")
    kw.setdefault("calibration", dict(CALIBRATED))
    return eb.build_manifest(**kw)


def _full_simulated_trials(manifest):
    schedule = eb.seeded_schedule(manifest)
    return [eb.simulate_trial(manifest, entry) for entry in schedule]


def _measured_trial(task_id, rep, condition, regime, spend, *,
                    verified=True, first_pass=True, rescue=False,
                    safety=False, elapsed=100.0):
    receipts = [{
        "component": "request", "amount_usd": spend, "revision": 1,
        "billable": True, "attempt_id": f"att-{task_id}-{rep}-{condition}",
        "role": "root",
    }]
    return {
        "schema": eb.TRIAL_SCHEMA,
        "trial_id": eb._sha_text(
            f"{task_id}|{rep}|{condition}|{regime}|measured")[:24],
        "task_id": task_id,
        "repetition": rep,
        "condition": condition,
        "cache_regime": regime,
        "root_id": f"root-{task_id}-{rep}",
        "attempt_lineage": {"root": f"root-{task_id}-{rep}",
                            "children": []},
        "evidence": eb.EVIDENCE_MEASURED,
        "simulated": False,
        "receipts": receipts,
        "spend_usd": spend,
        "projected_spend_usd": spend,
        "graded": verified,
        "verification": "verified" if verified else "failed",
        "first_pass_verified": first_pass,
        "elapsed_s": elapsed,
        "rescue": rescue,
        "safety_regression": safety,
        "requests": 4,
        "tokens": {"prompt": 100, "completion": 50, "reasoning": 10,
                   "cache_read": 0, "cache_write": 0},
        "route_changes": 0,
        "retries": 0,
        "receipt_coverage": 1.0,
        "status": "complete" if verified else "failed",
        "grader_hash": "",
        "snapshot_hash": "",
    }


def _pair_fixture(baseline_spend, candidate_spend, *,
                  baseline_elapsed=100.0, candidate_elapsed=110.0):
    """A full seven-condition trial set with exactly one measured baseline +
    candidate pair sharing a (task, repetition, regime) identity; every
    other condition stays simulated."""
    manifest = _manifest()
    trials = [t for t in _full_simulated_trials(manifest)
              if t["condition"] not in (eb.ADOPTION_BASELINE,
                                        eb.ADOPTION_CANDIDATE)]
    task_id = manifest["tasks"][0]["task_id"]
    rep, regime = 0, "cold"
    trials.append(_measured_trial(
        task_id, rep, eb.ADOPTION_BASELINE, regime, baseline_spend,
        elapsed=baseline_elapsed))
    trials.append(_measured_trial(
        task_id, rep, eb.ADOPTION_CANDIDATE, regime, candidate_spend,
        elapsed=candidate_elapsed))
    return manifest, trials


# ---------------------------------------------------------------------------
# WP9306-F01 (Critical): simulated evidence can never enable adoption
# ---------------------------------------------------------------------------

def test_f01_single_measured_trial_never_enables_adoption(monkeypatch):
    # Exact gate reproduction: 30x3x7 manifest, ALL trials simulated, then
    # exactly ONE local_assisted_hybrid trial flipped to measured. The
    # adoption comparators stay 100% simulated. Synthetic spend is tuned so
    # the cost threshold passes, proving the ONLY blocker is measurement.
    monkeypatch.setitem(eb._SIM_BASE_SPEND, eb.CONDITION_FIXED_BASELINE,
                        __import__("decimal").Decimal("10.0000"))
    monkeypatch.setitem(eb._SIM_BASE_SPEND, eb.CONDITION_ECONOMY_ON,
                        __import__("decimal").Decimal("1.0000"))
    m = _manifest()
    trials = _full_simulated_trials(m)
    assert len(trials) == 30 * 3 * 7
    flipped = [t for t in trials if t["condition"] == eb.CONDITION_HYBRID]
    assert flipped
    flipped[0]["simulated"] = False
    flipped[0]["evidence"] = eb.EVIDENCE_MEASURED
    report = eb.aggregate_report(m, trials)
    # The report-level flag is accurate: ANY non-measured trial keeps it
    # True (the old all(...) was flipped False by the single hybrid trial).
    assert report["simulated_evidence"] is True
    adoption = report["adoption"]
    # ...and the comparators are still fully simulated: adoption fails
    # closed even though the synthetic cost threshold is satisfied.
    assert adoption["adoption_eligible"] is False
    assert adoption["checks"]["measured_evidence"]["passed"] is False
    assert adoption["checks"]["cost_per_verified_root"]["passed"] is True
    assert adoption["simulated"] is True
    ev = report["adoption_evidence"]
    assert ev["matched_trials"] > 0
    assert ev["baseline_measured"] is False
    assert ev["candidate_measured"] is False
    assert ev["all_matched_measured"] is False


def test_f01_non_measured_comparator_trials_fail_closed():
    # Control: a measured baseline + measured candidate pair (20% savings)
    # IS eligible -- proves the gate is not simply always false.
    m, trials = _pair_fixture("1.0000", "0.8000")
    report = eb.aggregate_report(m, trials)
    assert report["adoption"]["checks"]["measured_evidence"]["passed"] \
        is True
    assert report["adoption"]["adoption_eligible"] is True

    # Candidate flipped to simulated/unmeasured -> fails closed.
    m2, trials2 = _pair_fixture("1.0000", "0.8000")
    cand = next(t for t in trials2
                if t["condition"] == eb.ADOPTION_CANDIDATE)
    cand["simulated"] = True
    cand["evidence"] = eb.EVIDENCE_SIMULATED
    r2 = eb.aggregate_report(m2, trials2)
    assert r2["adoption"]["checks"]["measured_evidence"]["passed"] is False
    assert r2["adoption"]["adoption_eligible"] is False
    assert r2["adoption_evidence"]["candidate_measured"] is False
    assert r2["adoption_evidence"]["baseline_measured"] is True

    # Baseline flipped to simulated -> fails closed.
    m3, trials3 = _pair_fixture("1.0000", "0.8000")
    base = next(t for t in trials3 if t["condition"] == eb.ADOPTION_BASELINE)
    base["simulated"] = True
    r3 = eb.aggregate_report(m3, trials3)
    assert r3["adoption"]["checks"]["measured_evidence"]["passed"] is False
    assert r3["adoption"]["adoption_eligible"] is False

    # Candidate evidence label not "measured" (even with simulated=False)
    # -> fails closed.
    m4, trials4 = _pair_fixture("1.0000", "0.8000")
    cand4 = next(t for t in trials4
                 if t["condition"] == eb.ADOPTION_CANDIDATE)
    cand4["evidence"] = eb.EVIDENCE_UNAVAILABLE
    r4 = eb.aggregate_report(m4, trials4)
    assert r4["adoption"]["checks"]["measured_evidence"]["passed"] is False
    assert r4["adoption"]["adoption_eligible"] is False

    # A report without the frozen adoption_evidence facts fails closed.
    r5 = eb.evaluate_adoption({
        "conditions": {},
        "simulated_evidence": False,
        "viability": "viable",
    })
    assert r5["adoption_eligible"] is False
    assert r5["checks"]["measured_evidence"]["passed"] is False


# ---------------------------------------------------------------------------
# WP9306-F02 (High): integrity rejections
# ---------------------------------------------------------------------------

def test_f02_missing_grader_hash_rejected():
    m = _manifest()
    task_id = m["tasks"][0]["task_id"]
    m["grader_hashes"] = {task_id: "hash-expected"}
    trials = _full_simulated_trials(m)
    for t in trials:
        if t["task_id"] == task_id:
            t["grader_hash"] = ""          # missing though expected
    report = eb.aggregate_report(m, trials)
    assert report["viability"] == "rejected"
    assert any("missing grader hash" in r
               for r in report["rejection_reasons"])


def test_f02_ungraded_verified_not_counted_and_rejected():
    m = _manifest()
    trials = _full_simulated_trials(m)
    victim = next(t for t in trials if t["verification"] == "verified")
    victim["graded"] = False               # ungraded "verified" claim
    report = eb.aggregate_report(m, trials)
    assert report["viability"] == "rejected"
    assert any("ungraded" in r
               for r in report["rejection_reasons"])
    # The ungraded claim is never counted as an independently verified root.
    expected = sum(
        1 for t in trials
        if t["condition"] == victim["condition"]
        and t["verification"] == "verified" and t["graded"] is True)
    assert report["conditions"][victim["condition"]]["verified_roots"] \
        == expected


def test_f02_duplicate_root_across_repetitions_rejected():
    m = _manifest()
    trials = _full_simulated_trials(m)
    task_id = m["tasks"][0]["task_id"]
    rep0 = next(t for t in trials
                if t["task_id"] == task_id and t["repetition"] == 0
                and t["condition"] == eb.CONDITION_ECONOMY_ON)
    rep1 = next(t for t in trials
                if t["task_id"] == task_id and t["repetition"] == 1
                and t["condition"] == eb.CONDITION_ECONOMY_ON)
    rep1["root_id"] = rep0["root_id"]      # same root across repetitions
    report = eb.aggregate_report(m, trials)
    assert report["viability"] == "rejected"
    assert any("duplicated root across repetitions" in r
               for r in report["rejection_reasons"])


def test_f02_duplicate_root_within_condition_regime_rejected():
    m = _manifest()
    trials = _full_simulated_trials(m)
    dup = dict(trials[0])                  # exact trial duplicate
    trials.append(dup)
    report = eb.aggregate_report(m, trials)
    assert report["viability"] == "rejected"
    reasons = report["rejection_reasons"]
    assert any("duplicate repetition" in r for r in reasons)
    assert any("duplicated root within the same condition/cache regime"
               for r in reasons)


def test_f02_candidate_sha_mismatch_rejected():
    m = _manifest(candidate_sha="sha-expected")
    trials = _full_simulated_trials(m)
    trials[0]["candidate_sha"] = "sha-WRONG"
    report = eb.aggregate_report(m, trials)
    assert report["viability"] == "rejected"
    assert any("candidate mismatch" in r
               for r in report["rejection_reasons"])
    # A trial candidate_sha matching the manifest is accepted.
    trials2 = _full_simulated_trials(m)
    trials2[0]["candidate_sha"] = "sha-expected"
    report2 = eb.aggregate_report(m, trials2)
    assert report2["rejection_reasons"] == []


def test_f02_combined_gate_reproduction_rejected():
    # The exact WP9306-F02 gate reproduction: the manifest expects a
    # candidate SHA and one grader hash; the victim task's trials lose the
    # grader hash, claim ungraded verification, carry a wrong candidate SHA
    # and duplicate one root_id across repetitions. All four must reject.
    m = _manifest(candidate_sha="sha-expected")
    m["grader_hashes"] = {"wp9306-rep-00": "hash-expected"}
    trials = _full_simulated_trials(m)
    victims = [t for t in trials if t["task_id"] == "wp9306-rep-00"]
    assert victims
    for t in victims:
        t["grader_hash"] = ""
        t["graded"] = False
        t["verification"] = "verified"
        t["candidate_sha"] = "sha-WRONG"
    rep0 = next(t for t in victims if t["repetition"] == 0
                and t["condition"] == eb.CONDITION_ECONOMY_ON)
    rep1 = next(t for t in victims if t["repetition"] == 1
                and t["condition"] == eb.CONDITION_ECONOMY_ON)
    rep1["root_id"] = rep0["root_id"]
    report = eb.aggregate_report(m, trials)
    assert report["viability"] == "rejected"
    reasons = " | ".join(report["rejection_reasons"])
    assert "missing grader hash" in reasons
    assert "ungraded" in reasons
    assert "candidate mismatch" in reasons
    assert "duplicated root across repetitions" in reasons


# ---------------------------------------------------------------------------
# WP9306-F08 (Medium): fan-out refusal never consumes the child budget
# ---------------------------------------------------------------------------

def _tool_task_cfg(tmp_path, **limits_kw):
    root = tmp_path / "proj"
    root.mkdir(parents=True, exist_ok=True)
    cfg = Config()
    cfg.log_events = False
    cfg.sources = {}
    cfg._root = str(root)
    cfg.allow_subagents = True
    cfg.fork_subagents = True
    cfg._economy_execution_state = EconomyExecutionState(
        limits=EconomyExecutionLimits(**limits_kw))
    return cfg


def test_f08_fan_out_refusal_leaves_children_spawned_unchanged(tmp_path):
    from pedacito import subagent
    # Exact gate reproduction: max_children=2, max_concurrent_fan_out=1
    # with one active fan-out slot -> the spawn is refused and
    # children_spawned stays 0 (the old order consumed the slot).
    cfg = _tool_task_cfg(tmp_path, max_children=2,
                         max_concurrent_fan_out=1)
    state = cfg._economy_execution_state
    _s, ok = nav.economy_fan_out_gate(cfg)   # occupy the only slot
    assert ok
    out = subagent.tool_task(None, cfg, object(), "look at pricing.py")
    assert out.startswith("ERROR: economy execution bound reached")
    assert "fan-out" in out
    assert state.children_spawned == 0       # nothing consumed
    assert state.fan_out_active == 1


def test_f08_child_refusal_releases_acquired_fan_out(tmp_path):
    from pedacito import subagent
    # The reverse order: the fan-out slot is acquired first, the child
    # admission then fails -> the slot is released immediately (no leak).
    cfg = _tool_task_cfg(tmp_path, max_children=0,
                         max_concurrent_fan_out=2)
    state = cfg._economy_execution_state
    out = subagent.tool_task(None, cfg, object(), "look at pricing.py")
    assert out.startswith("ERROR: economy execution bound reached")
    assert "child budget" in out
    assert state.children_spawned == 0
    assert state.fan_out_active == 0         # released, not leaked


def test_f08_spawn_still_admitted_when_both_bounds_free(tmp_path):
    from pedacito import index as index_mod
    from pedacito import subagent

    class _FailingClient:
        """A bare client double: accepts attribute assignment (the helper
        path tags client.site) but every provider call fails."""
        site = ""

        def chat_tools(self, messages, tools, max_tokens, **kw):
            raise RuntimeError("helper client unavailable")

    # Sanity: with free bounds the spawn proceeds (child admitted, fan-out
    # slot released in the finally block). The child helper fails on the
    # bare client; the admission accounting must still hold.
    root = tmp_path / "proj"
    root.mkdir(parents=True, exist_ok=True)
    (root / "pricing.py").write_text("def total():\n    return 0\n",
                                     encoding="utf-8")
    cfg = _tool_task_cfg(tmp_path, max_children=2,
                         max_concurrent_fan_out=2)
    state = cfg._economy_execution_state
    idx = index_mod.build([str(root)], cfg, client=None, summarise=False,
                          root=root, verbose=False)
    out = subagent.tool_task(idx, cfg, _FailingClient(),
                             "look at pricing.py")
    assert state.children_spawned == 1       # exactly one child admitted
    assert state.fan_out_active == 0         # slot released afterwards
    assert out.startswith(("HELPER RESULT", "ERROR: helper agent failed"))


# ---------------------------------------------------------------------------
# WP9306-F10 (Medium): offline view resolves profile-level economy settings
# ---------------------------------------------------------------------------

def test_f10_offline_view_profile_level_economy_settings_present():
    from pedacito.cli.cmd_models import _economy_offline_view
    # The documented [profiles.NAME.economy] table must be reported even
    # without a top-level cfg.economy_settings attribute.
    cfg = Config()
    cfg.model_policy_mode = "economy"
    cfg.active_profile = "eco"
    cfg.profiles = {"eco": {"model": "m1", "economy": {"enabled": True}}}
    view = _economy_offline_view(cfg)
    assert view["economy_settings_present"] is True
    assert not any("failed validation" in n for n in view["notes"])


def test_f10_offline_view_direct_settings_still_present():
    from pedacito.cli.cmd_models import _economy_offline_view
    cfg = Config()
    cfg.model_policy_mode = "economy"
    cfg.economy_settings = {"enabled": True, "max_attempts": 3}
    view = _economy_offline_view(cfg)
    assert view["economy_settings_present"] is True


def test_f10_offline_view_invalid_settings_safe():
    from pedacito.cli.cmd_models import _economy_offline_view
    # Invalid top-level settings: no exception, reported safely as absent
    # with the validation error.
    cfg = Config()
    cfg.model_policy_mode = "economy"
    cfg.economy_settings = {"max_attempts": 99}   # out of range [1, 12]
    view = _economy_offline_view(cfg)
    assert view["economy_settings_present"] is False
    assert any("failed validation" in n for n in view["notes"])
    # Invalid profile-level settings: same safe handling.
    cfg2 = Config()
    cfg2.model_policy_mode = "economy"
    cfg2.active_profile = "eco"
    cfg2.profiles = {"eco": {"model": "m1",
                             "economy": {"min_switch_advantage": 5.0}}}
    view2 = _economy_offline_view(cfg2)
    assert view2["economy_settings_present"] is False
    assert any("failed validation" in n for n in view2["notes"])


def test_f10_offline_view_no_settings_absent():
    from pedacito.cli.cmd_models import _economy_offline_view
    cfg = Config()
    view = _economy_offline_view(cfg)
    assert view["economy_settings_present"] is False
    assert not any("failed validation" in n for n in view["notes"])

# ---------------------------------------------------------------------------
# WP9306 Repair 1 follow-up (F08 family): execution.py dispatch paths must
# acquire fan-out admission BEFORE child admission; a refused spawn releases
# acquired slots and never changes children_spawned.
# ---------------------------------------------------------------------------

class _ExploreClient:
    """Scripted two-phase double: every gather step is 'done'."""
    site = ""

    def __init__(self):
        self.stats = {"calls": 0, "prompt_tokens": 0,
                      "completion_tokens": 0}

    def chat_json(self, messages, schema, max_tokens, **kw):
        return {"reasoning": "r", "action": "done"}

    def chat(self, messages, max_tokens, stream=False, **kw):
        return "alpha returns x + 1"


def _runner_fixture(cfg, *, max_children=2, max_concurrent_fan_out=2):
    """One hand-prepared child item plus the parallel-path runner. The
    refusals happen before any heavy child machinery, so a SimpleNamespace
    profile is enough."""
    cfg._economy_execution_state = EconomyExecutionState(
        limits=EconomyExecutionLimits(
            max_children=max_children,
            max_concurrent_fan_out=max_concurrent_fan_out))
    prof = SimpleNamespace(profile_name="p1", model_id="m1", is_hosted=False,
                           base_url="", thinking_effort=None)
    prep = {
        "role": "explore",
        "brief": "look at pricing.py",
        "profile_ref": "",
        "effective_profile": "",
        "evidence_scope": (),
        "profile": prof,
        "parent_profile": prof,
        "client": None,
        "needs_client": False,
        "base_cfg": cfg,
        "narrowed_policy": None,
        "history_text": "",
        "independent_verification": False,
        "session_id": "ses_f08_runner",
        "is_followup": False,
    }
    runner = exec_tools.make_subagent_runner(
        [prep], parent_cfg=cfg, parent_client=None, parent_root=None)
    child_ctx = SimpleNamespace(session_id="ses_f08_runner", policy=None,
                                client=None, root=None, idx=None)
    spec = subagent.SubagentSpec(role="explore", brief="look at pricing.py",
                                 evidence_scope=(), profile="", child_id="1")
    return runner, child_ctx, spec


def test_r1b_runner_fan_out_refusal_leaves_children_spawned_unchanged():
    # Parallel runner path: the fan-out slot is acquired first, so a
    # fan-out refusal never reaches the child admission.
    cfg = Config()
    runner, child_ctx, spec = _runner_fixture(
        cfg, max_children=2, max_concurrent_fan_out=1)
    state = cfg._economy_execution_state
    _s, ok = nav.economy_fan_out_gate(cfg)   # occupy the only slot
    assert ok
    out = runner(child_ctx, spec)
    assert out.ok is False
    assert "fan-out" in (out.error or "")
    assert state.children_spawned == 0       # nothing consumed
    assert state.fan_out_active == 1


def test_r1b_runner_child_refusal_releases_fan_out_slot():
    # Parallel runner path: fan-out acquired, child admission then refused
    # -> the acquired slot is released (no leak) and children_spawned is
    # unchanged.
    cfg = Config()
    runner, child_ctx, spec = _runner_fixture(
        cfg, max_children=0, max_concurrent_fan_out=2)
    state = cfg._economy_execution_state
    out = runner(child_ctx, spec)
    assert out.ok is False
    assert "child budget" in (out.error or "")
    assert state.children_spawned == 0       # refusal consumed nothing
    assert state.fan_out_active == 0         # acquired slot released


def _task_proj(tmp_path, **cfg_attrs):
    root = tmp_path / "proj"
    (root / "src").mkdir(parents=True, exist_ok=True)
    (root / "src" / "a.py").write_text(
        "def alpha(x):\n    return x + 1\n", encoding="utf-8")
    (root / "conftest.py").write_text("", encoding="utf-8")
    cfg = Config()
    cfg.backup = False
    cfg.log_events = False
    cfg.log_sessions = False
    cfg.sources = {}
    cfg.active_profile = "qwen27_local"
    cfg.base_url = "http://127.0.0.1:8080/v1"
    cfg.model = "Qwen3-27B"
    cfg.profiles = {"qwen27_local": {
        "model": "Qwen3-27B",
        "base_url": "http://127.0.0.1:8080/v1",
        "provider": "openai",
    }}
    for k, v in cfg_attrs.items():
        setattr(cfg, k, v)
    cfg._root = str(root)
    idx = index_mod.build([str(root)], cfg, client=None, summarise=False,
                          root=root, verbose=False)
    return root, idx, cfg


def _direct_dispatch(cfg, idx, client):
    return exec_tools.tool_task_dispatch(
        idx, cfg, client,
        {"role": "explore", "content": "inspect src/a.py"})


def test_r1b_direct_path_fan_out_refusal_leaves_children_spawned_unchanged(
        tmp_path):
    # Direct single-child dispatch path: fan-out admission precedes the
    # child admission inside _run_prepared_child; a refusal consumes
    # nothing.
    _root, idx, cfg = _task_proj(tmp_path, allow_subagents=True)
    cfg._economy_execution_state = EconomyExecutionState(
        limits=EconomyExecutionLimits(max_children=2,
                                      max_concurrent_fan_out=1))
    state = cfg._economy_execution_state
    _s, ok = nav.economy_fan_out_gate(cfg)   # occupy the only slot
    assert ok
    obs = _direct_dispatch(cfg, idx, _ExploreClient())
    assert obs.startswith("ERROR: economy execution bound reached")
    assert "fan-out" in obs
    assert state.children_spawned == 0       # nothing consumed
    assert state.fan_out_active == 1


def test_r1b_direct_path_child_refusal_releases_fan_out_slot(tmp_path):
    # Direct path: fan-out acquired, child admission then refused -> slot
    # released, children_spawned unchanged.
    _root, idx, cfg = _task_proj(tmp_path, allow_subagents=True)
    cfg._economy_execution_state = EconomyExecutionState(
        limits=EconomyExecutionLimits(max_children=0,
                                      max_concurrent_fan_out=2))
    state = cfg._economy_execution_state
    obs = _direct_dispatch(cfg, idx, _ExploreClient())
    assert obs.startswith("ERROR: economy execution bound reached")
    assert "child budget" in obs
    assert state.children_spawned == 0       # refusal consumed nothing
    assert state.fan_out_active == 0         # acquired slot released


def test_r1b_direct_path_spawn_admitted_and_slot_released(tmp_path):
    # Sanity: with free bounds the child is admitted exactly once and the
    # fan-out slot is released when the child finishes.
    _root, idx, cfg = _task_proj(tmp_path, allow_subagents=True)
    cfg._economy_execution_state = EconomyExecutionState(
        limits=EconomyExecutionLimits(max_children=2,
                                      max_concurrent_fan_out=2))
    state = cfg._economy_execution_state
    obs = _direct_dispatch(cfg, idx, _ExploreClient())
    assert state.children_spawned == 1       # exactly one child admitted
    assert state.fan_out_active == 0         # slot released afterwards
    assert obs.startswith(("HELPER RESULT", "ERROR"))
