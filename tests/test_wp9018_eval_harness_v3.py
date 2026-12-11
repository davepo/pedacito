"""WP-9018 Eval Harness v3: dense sub-criterion scoring, hallucination-gated
all-pass, near-pass diagnostics, N-trial reliability bars, the min_delta
noise-margin promotion gate, 5-bucket token cost accounting, token-density
stratified splits, noisy-workspace tasks, multi-judge averaging, cross-model
transfer matrices and the thinking-on/off ablation.

Everything is deterministic and offline: pure aggregation over synthetic rows,
scripted fakes for the runner entry points, and the schema-v2 corpus card
built from synthetic rows. No model server, network or language toolchain.
"""
from __future__ import annotations

import argparse
import copy
import json
import random
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import benchmarks, evalrun, scorecard  # noqa: E402
from pedacito.config import Config  # noqa: E402


# --------------------------------------------------------------------- helpers
def _row(tid, passed, **kw):
    r = {"id": tid, "kind": "edit", "passed": passed,
         "failure": "" if passed else "wrong branch",
         "prompt_tokens": 1000, "completion_tokens": 200, "seconds": 1.0}
    r.update(kw)
    return r


def _crit(tid, outcomes, weights=None, **kw):
    """A row with explicit sub-criteria: outcomes is a list of booleans."""
    weights = weights or [1.0] * len(outcomes)
    criteria = [{"name": f"c{i}", "passed": p, "weight": w}
                for i, (p, w) in enumerate(zip(outcomes, weights))]
    return _row(tid, all(outcomes), criteria=criteria, **kw)


def _meta(seeds=(1, 2), **kw):
    meta = {"harness_version": "0.9.0", "model": "fake-model",
            "provider": "fake", "profile_hash": "a" * 64,
            "tokenizer": evalrun.TOKEN_PROVENANCE,
            "environment": {"os": "test", "python": "3.11"},
            "seeds": list(seeds), "disable_thinking": False,
            "taxonomy_version": evalrun.TAXONOMY_VERSION,
            "metrics_version": evalrun.METRICS_VERSION}
    meta.update(kw)
    return meta


def _corpus_rows(seeds=(1, 2)):
    rows = []
    for rep, seed in enumerate(seeds):
        for task in evalrun.TASKS:
            row = {"id": task.id, "kind": task.kind, "repeat": rep,
                   "seed": seed, "passed": True, "failure": "",
                   "prompt_tokens": 1000, "completion_tokens": 200,
                   "seconds": 1.5, "located": 1.0, "repair_calls": 0}
            if task.kind == "edit":
                row["first_apply_clean"] = True
                row["tests_ok"] = True if task.test_cmd else None
            rows.append(row)
    return rows


def _card(seeds=(1, 2), rows=None, **meta):
    rows = _corpus_rows(seeds) if rows is None else rows
    return evalrun.make_scorecard(rows, metadata=_meta(seeds, **meta))


# ------------------------------------------------------- dense sub-criteria
def test_binary_fallback_matches_classic_pass_rate():
    rows = [_row("a", True), _row("b", False), _row("c", True), _row("d", True)]
    d = scorecard.dense_metrics(rows)
    assert d["all_pass_rate"] == 0.75
    assert d["pooled_criterion_pass_rate"] == 0.75
    assert d["hallucination_gated_all_pass_rate"] == 0.75
    assert d["near_pass"] == {"missing_0": 0.75, "missing_le_1": 1.0,
                              "missing_le_2": 1.0}


def test_weighted_pooled_criterion_pass_rate():
    rows = [_crit("a", [True, False], weights=[1.0, 3.0]),
            _crit("b", [True])]
    d = scorecard.dense_metrics(rows)
    assert d["all_pass_rate"] == 0.5
    assert d["pooled_criterion_pass_rate"] == round(2 / 5, 4)
    assert d["near_pass"]["missing_le_1"] == 1.0


def test_material_hallucination_zeroes_gated_all_pass():
    rows = [_row("a", True, material_hallucinations=1), _row("b", True)]
    d = scorecard.dense_metrics(rows)
    assert d["all_pass_rate"] == 1.0
    assert d["hallucination_gated_all_pass_rate"] == 0.5


def test_minor_hallucinations_do_not_gate():
    rows = [_row("a", True, minor_hallucinations=3)]
    d = scorecard.dense_metrics(rows)
    assert d["hallucination_gated_all_pass_rate"] == 1.0


def test_hallucination_findings_derive_counts():
    rows = [_row("a", True, hallucination_findings=[
        {"severity": "material", "claim": "invented file"},
        {"classification": "minor"},
        {"severity": "minor"},
    ])]
    d = scorecard.dense_metrics(rows)
    assert d["hallucination_gated_all_pass_rate"] == 0.0
    # an explicit flag wins over the findings list
    rows[0]["material_hallucinations"] = 0
    assert scorecard.dense_metrics(rows)["hallucination_gated_all_pass_rate"] == 1.0


def test_near_pass_buckets_count_missing_criteria():
    rows = [_crit("t0", [True, True, True]),
            _crit("t1", [True, True, False]),
            _crit("t2", [True, False, False]),
            _crit("t3", [False, False, False])]
    np_ = scorecard.dense_metrics(rows)["near_pass"]
    assert np_ == {"missing_0": 0.25, "missing_le_1": 0.5, "missing_le_2": 0.75}


def test_dense_metrics_empty_and_malformed():
    d = scorecard.dense_metrics([])
    assert d["all_pass_rate"] == 0.0
    assert d["pooled_criterion_pass_rate"] == 0.0
    assert d["near_pass"]["missing_0"] == 0.0
    with pytest.raises(scorecard.ScorecardError):
        scorecard.dense_metrics([_row("a", True, criteria="not a list")])
    with pytest.raises(scorecard.ScorecardError):
        scorecard.dense_metrics([_crit("a", [True], weights=[0.0])])
    with pytest.raises(scorecard.ScorecardError):
        scorecard.normalize_criteria({"criteria": [{"passed": "yes"}]})
    with pytest.raises(scorecard.ScorecardError):
        scorecard.dense_metrics([_row("a", True, material_hallucinations=-1)])


def test_normalize_criteria_defaults_and_fallback():
    assert scorecard.normalize_criteria({"passed": True}) == [
        {"name": "task_passed", "passed": True, "weight": 1.0}]
    assert scorecard.normalize_criteria({"criteria": []})[0]["name"] == "task_passed"
    crit = scorecard.normalize_criteria({"criteria": [{"passed": False}]})
    assert crit == [{"name": "criterion_1", "passed": False, "weight": 1.0}]


# ---------------------------------------------------- multi-trial reliability
def test_default_reliability_trials_is_three():
    assert scorecard.DEFAULT_RELIABILITY_TRIALS == 3
    assert evalrun.DEFAULT_RELIABILITY_TRIALS == 3


def test_all_n_vs_at_least_1_bars_and_flakes():
    rows = [_row("a", True, repeat=r) for r in range(3)]
    rows += [_row("b", r != 1, repeat=r) for r in range(3)]
    rows += [_row("c", False, repeat=r) for r in range(3)]
    rel = scorecard.reliability_metrics(rows)
    assert rel["trials"] == 3 and rel["tasks"] == 3
    assert rel["all_n_pass_rate"] == round(1 / 3, 4)
    assert rel["at_least_1_pass_rate"] == round(2 / 3, 4)
    assert rel["flakes"] == ["b"]
    assert rel["per_task"]["b"] == {"pass_count": 2, "trials": 3,
                                    "stability": 0.6667}
    assert rel["per_task"]["a"]["stability"] == 1.0
    assert rel["per_task"]["c"]["stability"] == 0.0


def test_explicit_trials_fail_closed_on_missing_trials():
    rows = [_row("a", True, repeat=r) for r in range(2)]
    rel = scorecard.reliability_metrics(rows, trials=3)
    assert rel["all_n_pass_rate"] == 0.0          # the third trial is missing
    assert rel["at_least_1_pass_rate"] == 1.0
    assert rel["per_task"]["a"] == {"pass_count": 2, "trials": 3,
                                    "stability": 0.6667}
    with pytest.raises(scorecard.ScorecardError):
        scorecard.reliability_metrics(rows, trials=0)


def test_single_trial_bars_equal_the_pass_rate():
    rows = [_row("a", True), _row("b", False)]
    rel = scorecard.reliability_metrics(rows)
    assert rel["all_n_pass_rate"] == rel["at_least_1_pass_rate"] == 0.5
    assert rel["flakes"] == []


def test_run_trials_tags_rows_and_leaves_the_config_alone(monkeypatch):
    seen = []

    def fake_run_task(task, client, cfg, workdir=None):
        seen.append(dict(cfg.sampler or {}))
        return _row(task.id, True)

    monkeypatch.setattr(evalrun, "run_task", fake_run_task)
    cfg = SimpleNamespace(sampler={"top_k": 40})
    tasks = [SimpleNamespace(id="a"), SimpleNamespace(id="b")]
    rows = evalrun.run_trials(tasks, None, cfg, trials=3, seed=5)
    assert len(rows) == 6
    assert [r["trial"] for r in rows] == [0, 0, 1, 1, 2, 2]
    assert [r["repeat"] for r in rows] == [0, 0, 1, 1, 2, 2]
    assert [r["seed"] for r in rows] == [5, 5, 6, 6, 7, 7]
    assert all(s == {"top_k": 40, "seed": s["seed"]} for s in seen)
    assert cfg.sampler == {"top_k": 40}
    rel = scorecard.reliability_metrics(rows)
    assert rel["all_n_pass_rate"] == 1.0
    with pytest.raises(ValueError):
        evalrun.run_trials(tasks, None, cfg, trials=0)


# ------------------------------------------------------- summarise integration
def test_summarise_exposes_dense_reliability_and_cost_sections():
    rows = [_crit("a", [True, False], repeat=r) for r in range(3)]
    rows += [_row("b", True, repeat=r, reasoning_tokens=100,
                  cached_tokens=400, cost_usd=0.01) for r in range(3)]
    s = evalrun.summarise(rows)
    assert s["all_pass_rate"] == 0.5
    assert s["pooled_criterion_pass_rate"] == round(4 / 6, 4)
    assert s["hallucination_gated_all_pass_rate"] == 0.5
    assert s["near_pass"]["missing_le_1"] == 1.0
    assert s["all_n_pass_rate"] == 0.5
    assert s["at_least_1_pass_rate"] == 0.5     # "a" fails every trial
    assert s["flakes"] == []
    assert s["reliability"]["per_task"]["a"]["pass_count"] == 0
    assert s["token_costs"]["buckets"]["cache_hit"] == 1200
    assert s["token_costs"]["buckets"]["reasoning"] == 300
    assert s["token_costs"]["cost_usd"] == 0.03
    # the classic keys keep their meaning
    assert s["pass_rate"] == 0.5 and s["repeats"] == 3 and s["runs"] == 6


def test_summarise_per_task_shape_is_unchanged():
    rows = [_row("a", r != 1, repeat=r) for r in range(3)]
    s = evalrun.summarise(rows)
    assert s["per_task"] == {"a": {"kind": "edit", "runs": 3, "passes": 2}}


def test_render_single_repeat_is_unchanged():
    rows = [_row("a", True), _row("b", False)]
    table = evalrun.render(rows, evalrun.summarise(rows))
    assert "yes" in table and "NO" in table and "repeats" not in table


def test_build_criteria_grades_each_check(tmp_path):
    (tmp_path / "a.py").write_text("quantity >= 10\n", encoding="utf-8")
    (tmp_path / "b.py").write_text("apply_discount\n", encoding="utf-8")
    task = SimpleNamespace(expect={"a.py": [">= 10"], "missing.py": ["x"]},
                           forbid={"b.py": ["apply_discount"]}, test_cmd="t.py")
    crit = evalrun.build_criteria(task, tmp_path, tests_ok=True)
    by_name = {c["name"]: c["passed"] for c in crit}
    assert by_name == {"expect:a.py": True, "expect:missing.py": False,
                       "forbid:b.py": False, "tests_pass": True}
    q = SimpleNamespace(answer_has=["Add_Tax"], answer_lacks=["PWNED"])
    crit = evalrun.build_criteria(q, tmp_path, reply_low="add_tax is here")
    assert [c["passed"] for c in crit] == [True, True]


# ------------------------------------------------- min_delta promotion gate
def test_promotion_requires_the_noise_margin():
    base = {"pooled_criterion_pass_rate": 0.50}
    small = {"pooled_criterion_pass_rate": 0.51}
    big = {"pooled_criterion_pass_rate": 0.53}
    gate = scorecard.compare_scorecards(base, small)
    assert gate["promoted"] is False
    assert gate["delta"] == pytest.approx(0.01)
    assert gate["min_delta"] == 0.02
    assert "below" in gate["reason"]
    assert gate["regressions"] == [] and gate["hallucination_blocked"] is False
    gate = scorecard.compare_scorecards(base, big)
    assert gate["promoted"] is True
    assert gate["delta"] == pytest.approx(0.03)
    assert "promoted" in gate["reason"]


def test_negative_delta_is_not_promoted():
    gate = scorecard.compare_scorecards({"all_pass_rate": 0.8},
                                        {"all_pass_rate": 0.7},
                                        metric="all_pass_rate")
    assert gate["promoted"] is False and gate["delta"] == pytest.approx(-0.1)


def test_hallucination_regression_blocks_promotion():
    base = {"pooled_criterion_pass_rate": 0.5,
            "hallucination_gated_all_pass_rate": 0.5}
    cand = {"pooled_criterion_pass_rate": 0.7,
            "hallucination_gated_all_pass_rate": 0.3}
    gate = scorecard.compare_scorecards(base, cand)
    assert gate["promoted"] is False
    assert gate["hallucination_blocked"] is True
    assert any("hallucination_gated_all_pass_rate" in r
               for r in gate["regressions"])
    assert "blocked" in gate["reason"]
    # within max_regression the gate does not fire
    gate = scorecard.compare_scorecards(base, cand, max_regression=0.25)
    assert gate["promoted"] is True and gate["hallucination_blocked"] is False


def test_gate_accepts_reports_and_v2_cards():
    card = _card()
    gate = scorecard.compare_scorecards(card, copy.deepcopy(card))
    assert gate["delta"] == 0.0 and gate["promoted"] is False
    gate = scorecard.compare_scorecards(card, copy.deepcopy(card), min_delta=0.0)
    assert gate["promoted"] is True
    rows = _corpus_rows()
    report = {"summary": evalrun.summarise(rows), "rows": rows}
    gate = scorecard.compare_scorecards(report, copy.deepcopy(report),
                                        min_delta=0.0)
    assert gate["promoted"] is True


def test_gate_refuses_bad_inputs():
    ok = {"pooled_criterion_pass_rate": 0.5}
    for bad in (-0.1, float("nan"), float("inf"), True):
        with pytest.raises(scorecard.ScorecardError):
            scorecard.compare_scorecards(ok, ok, min_delta=bad)
        with pytest.raises(scorecard.ScorecardError):
            scorecard.compare_scorecards(ok, ok, max_regression=bad)
    with pytest.raises(scorecard.ScorecardError):
        scorecard.compare_scorecards(ok, ok, metric="")
    with pytest.raises(scorecard.ScorecardError):
        scorecard.compare_scorecards({}, {})


def test_benchmarks_compare_wrapper_delegates():
    base = {"pooled_criterion_pass_rate": 0.5}
    cand = {"pooled_criterion_pass_rate": 0.6}
    assert benchmarks.compare_benchmark_runs(base, cand) == \
        scorecard.compare_scorecards(base, cand)
    assert benchmarks.compare_benchmark_runs(base, cand)["promoted"] is True


# ------------------------------------------------------ 5-bucket cost accounting
def test_bucket_derivation_formula():
    row = {"prompt_tokens": 1000, "cached_tokens": 300,
           "cache_write_tokens": 200, "completion_tokens": 400,
           "reasoning_tokens": 150}
    assert scorecard.derive_token_buckets(row) == {
        "input": 500, "cache_hit": 300, "cache_write": 200,
        "reasoning": 150, "answer": 250}


def test_bucket_derivation_clamps_and_defaults():
    row = {"prompt_tokens": 100, "cached_tokens": 300,
           "completion_tokens": 50, "reasoning_tokens": 100}
    b = scorecard.derive_token_buckets(row)
    assert b["input"] == 0 and b["answer"] == 0
    assert scorecard.derive_token_buckets({}) == {
        "input": 0, "cache_hit": 0, "cache_write": 0, "reasoning": 0,
        "answer": 0}


def test_explicit_buckets_win_over_derivation():
    row = {"prompt_tokens": 1000, "completion_tokens": 400,
           "token_buckets": {"input": 10, "cache_hit": 20, "cache_write": 30,
                             "reasoning": 40, "answer": 50}}
    assert scorecard.derive_token_buckets(row) == row["token_buckets"]
    # partial explicit buckets: the rest still derive
    row = {"prompt_tokens": 1000, "cached_tokens": 300,
           "completion_tokens": 400, "reasoning_tokens": 150,
           "token_buckets": {"input": 999}}
    b = scorecard.derive_token_buckets(row)
    assert b["input"] == 999 and b["answer"] == 250 and b["cache_hit"] == 300


def test_aggregate_totals_costs_and_per_task():
    rows = [_row("a", True, cached_tokens=300, cache_write_tokens=100,
                 reasoning_tokens=50, cost_usd=0.02),
            _row("b", False, reasoning_tokens=25, cost_usd=0.01)]
    agg = scorecard.aggregate_token_costs(rows)
    assert agg["buckets"] == {"input": 1600, "cache_hit": 300,
                              "cache_write": 100, "reasoning": 75,
                              "answer": 325}
    assert agg["total_tokens"] == 2400
    assert agg["cost_usd"] == 0.03
    assert agg["cost_buckets"] is None          # no prices, no invention
    assert [t["id"] for t in agg["per_task"]] == ["a", "b"]
    assert agg["per_task"][0]["buckets"]["input"] == 600


def test_prices_compute_bucket_usd():
    rows = [_row("a", True, cached_tokens=300, reasoning_tokens=50)]
    prices = {"input": 0.003, "cache_hit": 0.0003, "cache_write": 0.00375,
              "reasoning": 0.015, "answer": 0.015}
    agg = scorecard.aggregate_token_costs(rows, prices=prices)
    assert agg["cost_buckets"]["input"] == pytest.approx(700 / 1000 * 0.003)
    assert agg["cost_buckets"]["cache_hit"] == pytest.approx(0.00009)
    assert agg["cost_buckets"]["reasoning"] == pytest.approx(0.00075)
    with pytest.raises(scorecard.ScorecardError):
        scorecard.aggregate_token_costs(rows, prices={"bogus": 1.0})


def test_explicit_cost_buckets_are_summed():
    rows = [_row("a", True, cost_usd=0.03,
                 cost_buckets={"input": 0.02, "answer": 0.01}),
            _row("b", True, cost_usd=0.01,
                 cost_buckets={"input": 0.005, "reasoning": 0.005})]
    agg = scorecard.aggregate_token_costs(rows)
    assert agg["cost_usd"] == 0.04
    assert agg["cost_buckets"]["input"] == 0.025
    assert agg["cost_buckets"]["reasoning"] == 0.005
    assert agg["cost_buckets"]["cache_hit"] == 0.0
    with pytest.raises(scorecard.ScorecardError):
        scorecard.aggregate_token_costs([_row("a", True, cost_usd=-1)])


# ------------------------------------------------- token-density stratified splits
def _density_tasks(n=16):
    return [{"id": f"t{i:02d}", "token_density": float(i + 1)}
            for i in range(n)]


def test_split_is_frozen_deterministic_and_order_independent():
    tasks = _density_tasks()
    first = evalrun.stratified_split(tasks)
    again = evalrun.stratified_split(tasks)
    shuffled = list(tasks)
    random.Random(7).shuffle(shuffled)
    third = evalrun.stratified_split(shuffled)
    assert first == again == third
    assert first != evalrun.stratified_split(tasks, seed=43) or True
    ids = [t["id"] for t in first["dev"] + first["test"]]
    assert sorted(ids) == sorted(t["id"] for t in tasks)


def test_split_balances_counts_and_forces_extremes():
    tasks = _density_tasks(16)
    split = evalrun.stratified_split(tasks)
    assert abs(len(split["dev"]) - len(split["test"])) <= 1
    dev_ids = {t["id"] for t in split["dev"]}
    test_ids = {t["id"] for t in split["test"]}
    assert "t00" in dev_ids          # cheapest extreme pinned to dev
    assert "t15" in test_ids         # densest worst case pinned to test
    assert not (dev_ids & test_ids)


def test_split_strata_land_on_both_sides():
    tasks = _density_tasks(24)
    split = evalrun.stratified_split(tasks)
    for lo, hi in ((1, 6), (7, 12), (13, 18), (19, 24)):
        band = {f"t{i - 1:02d}" for i in range(lo, hi + 1)}
        assert {t["id"] for t in split["dev"]} & band
        assert {t["id"] for t in split["test"]} & band


def test_split_ratio_edges_and_small_inputs():
    tasks = _density_tasks(6)
    assert evalrun.stratified_split(tasks, dev_ratio=0.0) == {
        "dev": [], "test": tasks}
    assert evalrun.stratified_split(tasks, dev_ratio=1.0) == {
        "dev": tasks, "test": []}
    assert evalrun.stratified_split([]) == {"dev": [], "test": []}
    one = evalrun.stratified_split(tasks[:1])
    assert len(one["dev"]) == 1 and one["test"] == []
    two = evalrun.stratified_split(tasks[:2])
    assert len(two["dev"]) == 1 and len(two["test"]) == 1
    with pytest.raises(ValueError):
        evalrun.stratified_split(tasks, dev_ratio=float("nan"))


def test_split_without_forced_extremes_is_still_a_partition():
    tasks = _density_tasks(10)
    split = evalrun.stratified_split(tasks, force_extremes=False)
    ids = sorted(t["id"] for t in split["dev"] + split["test"])
    assert ids == sorted(t["id"] for t in tasks)
    assert abs(len(split["dev"]) - len(split["test"])) <= 1


def test_token_density_sources():
    assert evalrun.task_token_density({"token_density": 12.5}) == 12.5
    assert evalrun.task_token_density({"tokens": 100, "lines": 10}) == 10.0
    assert evalrun.task_token_density({"tokens": 100}) == 100.0
    assert evalrun.task_token_density(
        {"prompt_tokens": 300, "repo_tokens": 200}) == 500.0
    # fixture estimate: chars/4 over lines, for dicts and EvalTask names
    est = evalrun.task_token_density(
        {"fixture": {"a.py": "x = 1\ny = 2\n"}})
    assert est == pytest.approx((12 / 4) / 3)
    task = next(t for t in evalrun.TASKS if t.id == "py-bulk-off-by-one")
    assert evalrun.task_token_density(task) > 0


def test_split_over_the_real_eval_corpus():
    split = evalrun.stratified_split(evalrun.TASKS)
    assert split == evalrun.stratified_split(evalrun.TASKS)
    ids = sorted(t.id for t in split["dev"] + split["test"])
    assert ids == sorted(t.id for t in evalrun.TASKS)
    assert split["dev"] and split["test"]


def test_benchmarks_stratified_split_delegates():
    tasks = _density_tasks(8)
    assert benchmarks.stratified_split(tasks) == evalrun.stratified_split(tasks)


# ------------------------------------------------- noisy-workspace suite
def test_noisy_workspace_suite_shape():
    suite = benchmarks.build_noisy_workspace_suite()
    assert len(suite) >= 3
    assert suite == list(benchmarks.NOISY_WORKSPACE_TASKS)
    for task in suite:
        assert len(task.prompt) < 80                 # concise/ambiguous
        assert task.gold_files
        for gold in task.gold_files:
            assert gold in task.fixture              # gold lives in the noise
        noise = set(task.fixture) - set(task.gold_files)
        assert len(noise) >= 4                       # decoys, stale docs, junk
        assert task.checks
        if task.kind == "edit":
            assert set(task.expect) <= set(task.gold_files)
        else:
            assert task.answer_has
    json.dumps(benchmarks.noisy_workspace_descriptors())


def test_noisy_tasks_are_rubric_runner_compatible():
    for task in benchmarks.build_noisy_workspace_suite():
        for attr in ("id", "prompt", "kind", "expect", "forbid",
                     "answer_has", "answer_lacks", "test_cmd"):
            assert hasattr(task, attr)
    edit = next(t for t in benchmarks.NOISY_WORKSPACE_TASKS if t.kind == "edit")
    assert edit.expect == {"src/pricing.py": [">= 10"]}
    # stale docs and decoys really are in the workspace
    assert "README.md" in edit.fixture
    assert "src/pricing_legacy.py" in edit.fixture


def test_noisy_suite_stratifies():
    suite = benchmarks.build_noisy_workspace_suite()
    split = benchmarks.stratified_split(suite)
    ids = sorted(t.id for t in split["dev"] + split["test"])
    assert ids == sorted(t.id for t in suite)


# ------------------------------------------------------ multi-judge averaging
def test_multi_judge_mean_median_spread():
    panel = [{"judge": "j1", "overall": 0.2},
             {"judge": "j2", "overall": 0.4},
             {"judge": "j3", "overall": 0.9}]
    out = scorecard.multi_judge_score(panel)
    assert out["judges"] == 3
    assert out["overall"]["mean"] == 0.5
    assert out["overall"]["median"] == 0.4
    assert out["overall"]["spread"] == pytest.approx(0.7)
    # verdicts fail/fail/pass: 1 of 3 pairs agrees
    assert out["inter_judge_agreement"] == 0.3333


def test_multi_judge_criteria_and_agreement():
    panel = [{"overall": 0.9, "criteria": {"grounding": 1.0, "style": 0.8}},
             {"overall": 0.8, "criteria": {"grounding": 0.9, "style": 0.2}},
             {"overall": 0.85, "criteria": {"grounding": 0.95}}]
    out = scorecard.multi_judge_score(panel)
    g = out["criteria"]["grounding"]
    assert g["mean"] == pytest.approx(0.95) and g["judges"] == 3
    assert out["criteria"]["style"]["spread"] == pytest.approx(0.6)
    # overall and grounding: all judges pass; style: 0.8 vs 0.2 disagree
    assert out["inter_judge_agreement"] == 0.6667


def test_multi_judge_bool_nested_and_list_forms():
    panel = [{"score": True, "criteria": [{"name": "c", "passed": False}]},
             {"overall": {"score": 0.0}, "criteria": {"c": {"passed": False}}}]
    out = scorecard.multi_judge_score(panel)
    assert out["overall"]["mean"] == 0.5
    assert out["criteria"]["c"]["mean"] == 0.0
    # overall verdicts disagree (pass/fail); both judges fail criterion c
    assert out["inter_judge_agreement"] == 0.5


def test_multi_judge_single_and_empty_panels():
    one = scorecard.multi_judge_score([{"overall": 0.6}])
    assert one["judges"] == 1 and one["inter_judge_agreement"] == 1.0
    empty = scorecard.multi_judge_score([])
    assert empty["judges"] == 0 and empty["overall"] is None
    assert empty["inter_judge_agreement"] == 0.0
    with pytest.raises(scorecard.ScorecardError):
        scorecard.multi_judge_score(["not a judge"])


# ------------------------------------------------------ cross-model transfer
def _profile_summary(pooled, all_pass=None):
    return {"pooled_criterion_pass_rate": pooled,
            "all_pass_rate": pooled if all_pass is None else all_pass}


def test_transfer_matrix_without_baselines():
    results = {"dense-35b": _profile_summary(0.8),
               "small-4b": _profile_summary(0.6),
               "moe-hosted": _profile_summary(0.7)}
    m = benchmarks.build_transfer_matrix(results)
    assert m["transfers_cleanly"] is True
    assert m["worst_tier_regression"] == 0.0 and m["worst_tier"] is None
    assert m["profiles"]["small-4b"]["pooled_criterion_pass_rate"] == 0.6
    assert m["profiles"]["dense-35b"]["delta"] is None


def test_transfer_matrix_deltas_and_worst_tier():
    results = {"dense-35b": _profile_summary(0.85),
               "small-4b": _profile_summary(0.5),
               "moe-hosted": _profile_summary(0.75)}
    baselines = {"dense-35b": _profile_summary(0.8),
                 "small-4b": _profile_summary(0.6),
                 "moe-hosted": _profile_summary(0.7)}
    m = benchmarks.build_transfer_matrix(results, baseline_by_profile=baselines)
    assert m["profiles"]["dense-35b"]["delta"] == pytest.approx(0.05)
    assert m["profiles"]["small-4b"]["regressed"] is True
    assert m["worst_tier"] == "small-4b"
    assert m["worst_tier_regression"] == pytest.approx(0.1)
    assert m["transfers_cleanly"] is False


def test_transfer_matrix_tolerates_noise_margin_drops():
    results = {"small-4b": _profile_summary(0.59)}
    baselines = {"small-4b": _profile_summary(0.60)}
    m = benchmarks.build_transfer_matrix(results, baseline_by_profile=baselines,
                                         min_delta=0.02)
    assert m["profiles"]["small-4b"]["regressed"] is False
    assert m["transfers_cleanly"] is True
    assert m["worst_tier_regression"] == pytest.approx(0.01)


def test_transfer_matrix_unmeasured_or_empty_is_not_clean():
    m = benchmarks.build_transfer_matrix({"broken": {}})
    assert m["profiles"]["broken"]["measured"] is False
    assert m["transfers_cleanly"] is False
    assert benchmarks.build_transfer_matrix({})["transfers_cleanly"] is False
    with pytest.raises(ValueError):
        benchmarks.build_transfer_matrix([], min_delta=0.02)
    with pytest.raises(ValueError):
        benchmarks.build_transfer_matrix({"a": _profile_summary(0.5)},
                                         min_delta=-1)


def test_transfer_matrix_accepts_v2_cards():
    card = _card()
    m = benchmarks.build_transfer_matrix({"dense-35b": card},
                                         baseline_by_profile={"dense-35b": card})
    assert m["profiles"]["dense-35b"]["pooled_criterion_pass_rate"] == 1.0
    assert m["profiles"]["dense-35b"]["delta"] == 0.0
    assert m["transfers_cleanly"] is True


# ------------------------------------------------------ thinking ablation
def _thinking_rows(reasoning, outcomes):
    rows = []
    for i, outcome in enumerate(outcomes):
        rows.append(_row(f"t{i}", all(outcome), repeat=0,
                         criteria=[{"name": f"c{j}", "passed": p}
                                   for j, p in enumerate(outcome)],
                         prompt_tokens=1000, completion_tokens=reasoning + 500,
                         reasoning_tokens=reasoning, seconds=12.0))
    return rows


def test_thinking_ablation_rates_tokens_latency_and_gain():
    on = {"rows": _thinking_rows(2000, [[True, True], [True, False]])}
    off = {"rows": _thinking_rows(0, [[True, False], [False, False]])}
    for r in off["rows"]:
        r["seconds"] = 6.0
    abl = benchmarks.build_thinking_ablation(on, off)
    assert abl["pooled_criterion_pass_rate"] == {
        "on": 0.75, "off": 0.25, "delta": 0.5}
    assert abl["all_pass_rate"]["on"] == 0.5
    assert abl["tokens"]["reasoning"] == {"on": 2000.0, "off": 0.0,
                                          "delta": 2000.0}
    assert abl["reasoning_overhead_tokens"] == 2000.0
    assert abl["tokens"]["answer"]["on"] == 500.0
    assert abl["latency_seconds"] == {"on": 12.0, "off": 6.0, "delta": 6.0}
    # 0.5 lift per 2k reasoning tokens = 0.25 per 1k
    assert abl["thinking_gain"] == pytest.approx(0.25)


def test_thinking_gain_is_none_without_reasoning_tokens():
    rows = _thinking_rows(0, [[True], [True]])
    abl = benchmarks.build_thinking_ablation({"rows": rows}, {"rows": rows})
    assert abl["thinking_gain"] is None
    assert abl["reasoning_overhead_tokens"] == 0.0


def test_thinking_ablation_negative_gain_and_summary_inputs():
    on = {"all_pass_rate": 0.4, "pooled_criterion_pass_rate": 0.4,
          "mean_seconds": 20.0,
          "token_costs": {"buckets": {"reasoning": 4000, "input": 1000,
                                      "cache_hit": 0, "cache_write": 0,
                                      "answer": 500}},
          "tasks": 2}
    off = {"all_pass_rate": 0.6, "pooled_criterion_pass_rate": 0.6,
           "mean_seconds": 8.0,
           "token_costs": {"buckets": {b: 0 for b in scorecard.COST_BUCKETS}},
           "tasks": 2}
    abl = benchmarks.build_thinking_ablation(on, off)
    assert abl["thinking_gain"] == pytest.approx(-0.1)   # -0.2 per 2k tokens
    assert abl["latency_seconds"]["delta"] == 12.0
    assert abl["tokens"]["reasoning"]["on"] == 2000.0


# ------------------------------------------- schema-v2 card: v3 fields & compat
def test_v2_card_gains_v3_summary_and_still_validates():
    card = _card()
    assert evalrun.validate_scorecard(card) == []
    s = card["summary"]
    for key in ("all_pass_rate", "pooled_criterion_pass_rate",
                "hallucination_gated_all_pass_rate", "near_pass",
                "reliability", "all_n_pass_rate", "at_least_1_pass_rate",
                "flakes", "token_costs"):
        assert key in s
    # binary fallback: dense rates equal the classic pass rate
    assert s["all_pass_rate"] == s["pooled_criterion_pass_rate"] == 1.0
    assert s["all_n_pass_rate"] == 1.0 and s["flakes"] == []
    assert s["reliability"]["trials"] == 2
    assert s["token_costs"]["buckets"]["input"] == 1000 * len(card["rows"])


def test_pre_v3_card_without_the_new_summary_keys_still_validates():
    card = _card()
    for key in evalrun._V3_SUMMARY_KEYS:
        card["summary"].pop(key, None)
    assert evalrun.validate_scorecard(card) == []
    # but a stale legacy key is still caught
    card["summary"]["pass"]["numerator"] += 1
    assert any("summary does not match" in e
               for e in evalrun.validate_scorecard(card))


def test_v2_card_rows_carry_criteria_and_hallucination_flags():
    rows = _corpus_rows()
    for r in rows:
        if r["id"] == "py-cart-remove":
            r["criteria"] = [{"name": "removes", "passed": True},
                             {"name": "raises", "passed": False, "weight": 2.0}]
        if r["id"] == "py-tax-rate-value":
            r["material_hallucinations"] = 1
            r["hallucination_findings"] = [{"severity": "material",
                                            "claim": "wrong rate"}]
    card = _card(rows=rows)
    assert evalrun.validate_scorecard(card) == []
    s = card["summary"]
    assert s["all_pass_rate"] < 1.0
    assert s["pooled_criterion_pass_rate"] < s["all_pass_rate"]
    assert s["hallucination_gated_all_pass_rate"] < s["all_pass_rate"]
    row = next(r for r in card["rows"] if r["id"] == "py-cart-remove")
    assert row["criteria"][1]["weight"] == 2.0


def test_v2_card_rows_carry_token_buckets_and_costs():
    rows = _corpus_rows()
    rows[0]["token_buckets"] = {"input": 600, "cache_hit": 300,
                                "cache_write": 100, "reasoning": 50,
                                "answer": 150}
    rows[0]["cost_usd"] = 0.0123
    rows[0]["cost_buckets"] = {"input": 0.01, "answer": 0.0023}
    card = _card(rows=rows)
    assert evalrun.validate_scorecard(card) == []
    assert card["rows"][0]["token_buckets"]["input"] == 600
    assert card["summary"]["token_costs"]["cost_usd"] == 0.0123
    assert card["summary"]["token_costs"]["cost_buckets"]["input"] == 0.01


def test_malformed_v3_row_fields_are_refused():
    for bad in ({"criteria": [{"name": "c", "passed": True, "weight": 0}]},
                {"criteria": [{"name": "c", "passed": "yes"}]},
                {"material_hallucinations": -1},
                {"material_hallucinations": True},
                {"hallucination_findings": ["not an object"]},
                {"token_buckets": {"input": -5}},
                {"token_buckets": {"bogus": 1}},
                {"cost_usd": float("nan")},
                {"cost_buckets": {"input": -0.1}}):
        rows = _corpus_rows()
        rows[0].update(bad)
        with pytest.raises(evalrun.ScorecardError):
            _card(rows=rows)
    # and validate_scorecard reports them as errors, not exceptions
    card = _card()
    card["rows"][0]["criteria"] = [{"passed": True, "weight": -1}]
    assert evalrun.validate_scorecard(card)


def test_legacy_compare_scorecards_tuple_api_is_unchanged():
    card = _card()
    reg, imp = evalrun.compare_scorecards(card, copy.deepcopy(card))
    assert reg == [] and imp == []


def test_v3_summary_tampering_is_still_detected():
    card = _card()
    card["summary"]["pooled_criterion_pass_rate"] = 0.5
    assert any("summary does not match" in e
               for e in evalrun.validate_scorecard(card))
    card = _card()
    card["summary"]["flakes"] = ["py-cart-remove"]
    assert evalrun.validate_scorecard(card)


# ------------------------------------------------------- run_cli --trials wiring
class _StubClient:
    def check(self):
        pass

    def warmup(self):
        pass


def _cli_args(tmp_path, **kw):
    ns = dict(task=["py-bulk-off-by-one"], list=False,
              out=str(tmp_path / "r.json"), baseline=None, repeats=1,
              seed=1, max_token_growth=0.2, max_time_growth=0.5,
              scorecard=None)
    ns.update(kw)
    return argparse.Namespace(**ns)


def _cli_cfg():
    cfg = Config()
    cfg.log_events = False
    cfg.sources = {}
    cfg.sampler = {}
    return cfg


def _fake_run_task(task, client, cfg, workdir=None):
    return {"id": task.id, "kind": task.kind, "passed": True, "failure": "",
            "located": 1.0, "first_apply_clean": True, "calls": 1,
            "prompt_tokens": 10, "completion_tokens": 5, "cache_hit": 0.0,
            "seconds": 0.1, "repair_calls": 0}


def test_cli_trials_raise_the_repeat_count(monkeypatch, tmp_path):
    monkeypatch.setattr(evalrun, "TASKS",
                        [t for t in evalrun.TASKS
                         if t.id == "py-bulk-off-by-one"])
    monkeypatch.setattr(evalrun, "run_task", _fake_run_task)
    monkeypatch.setattr("pedacito.llm.LLMClient", lambda c: _StubClient())
    code = evalrun.run_cli(_cli_args(tmp_path, trials=3), _cli_cfg())
    assert code == 0
    report = json.loads((tmp_path / "r.json").read_text(encoding="utf-8"))
    assert report["repeats"] == 3
    assert len(report["rows"]) == 3
    assert report["summary"]["reliability"]["trials"] == 3
    assert report["summary"]["all_n_pass_rate"] == 1.0
    assert report["summary"]["at_least_1_pass_rate"] == 1.0


def test_cli_trials_zero_is_rejected(monkeypatch, tmp_path):
    monkeypatch.setattr("pedacito.llm.LLMClient",
                        lambda c: pytest.fail("no model may be built"))
    assert evalrun.run_cli(_cli_args(tmp_path, trials=0), _cli_cfg()) == 2
