"""WP-9306 workstream B: offline benchmark comparator (plan §5/§7 matrix).

Covers the frozen wp9306.manifest.v1 / wp9306.trial.v1 / wp9306.report.v1
schemas, the seeded schedule reproducibility, the deterministic simulated
arms, the aggregation invariants (failed spend, unlisted descendants, zero
solves, unknown coverage, rejected duplicates/tampering/mismatches), the
adoption threshold edges at 20% and 10%, cap exhaustion, protected graders
(real grading isolation on an executable sample fixture), real client-to-
ledger evidence on a priced loopback ledger, and the rule that simulated
evidence can never enable adoption.

Offline only: no network, no paid probes, no model calls.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import economy_benchmark as eb
from pedacito import evalrun
from pedacito.config import Config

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
                    safety=False, elapsed=100.0, extra_receipts=()):
    receipts = [{
        "component": "request", "amount_usd": spend, "revision": 1,
        "billable": True, "attempt_id": f"att-{task_id}-{rep}-{condition}",
        "role": "root",
    }]
    receipts.extend(extra_receipts)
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
                  baseline_elapsed=100.0, candidate_elapsed=110.0,
                  baseline_fp=1, candidate_fp=1,
                  candidate_rescue=False, candidate_safety=0):
    """A full seven-condition trial set where baseline/candidate are measured
    (everything else simulated) so the adoption edges can be exercised. The
    simulated baseline/candidate rows are replaced by exactly one measured
    pair with a shared (task, repetition, regime) identity."""
    manifest = _manifest()
    trials = [t for t in _full_simulated_trials(manifest)
              if t["condition"] not in (eb.ADOPTION_BASELINE,
                                        eb.ADOPTION_CANDIDATE)]
    task_id = manifest["tasks"][0]["task_id"]
    rep, regime = 0, "cold"
    trials.append(_measured_trial(
        task_id, rep, eb.ADOPTION_BASELINE, regime, baseline_spend,
        first_pass=bool(baseline_fp), rescue=False,
        elapsed=baseline_elapsed))
    trials.append(_measured_trial(
        task_id, rep, eb.ADOPTION_CANDIDATE, regime, candidate_spend,
        first_pass=bool(candidate_fp), rescue=bool(candidate_rescue),
        safety=bool(candidate_safety), elapsed=candidate_elapsed))
    return manifest, trials


# ---------------------------------------------------------------------------
# Manifest + schedule freezing
# ---------------------------------------------------------------------------

def test_manifest_deterministic_and_complete():
    m1 = _manifest(baseline_identity="v0.9.2-abc")
    m2 = _manifest(baseline_identity="v0.9.2-abc")
    assert m1 == m2
    assert m1["schema"] == eb.MANIFEST_SCHEMA
    assert len(m1["tasks"]) >= eb.MIN_TASKS
    assert m1["repetitions"] >= 3
    assert m1["condition_order"] == list(eb.CONDITION_IDS)
    assert "cold" in m1["cache_regimes"] and "warm" in m1["cache_regimes"]
    assert eb.RESERVED_V098_FIXTURE_MARKER in m1["reserved_fixtures"]
    assert m1["historical_baseline_available"] is True
    assert eb.validate_manifest(m1) == []


def test_manifest_rejects_too_few_tasks_and_reps():
    m = _manifest(tasks=_manifest()["tasks"][:5])
    errors = eb.validate_manifest(m)
    assert any("representative tasks" in e for e in errors)
    m2 = _manifest(repetitions=2)
    errors2 = eb.validate_manifest(m2)
    assert any("repetitions" in e for e in errors2)


def test_seeded_schedule_reproducible_and_seed_sensitive():
    m = _manifest()
    s1 = eb.seeded_schedule(m)
    s2 = eb.seeded_schedule(_manifest())
    assert s1 == s2                      # same manifest -> same schedule
    assert len(s1) == (eb.MIN_TASKS) * m["repetitions"] * \
        len(eb.CONDITION_IDS)
    m_other = _manifest()
    m_other["seed"] = m["seed"] + 1
    s3 = eb.seeded_schedule(m_other)
    assert len(s3) == len(s1)
    order1 = [e["task_id"] for e in s1[:7]]
    order3 = [e["task_id"] for e in s3[:7]]
    assert order1 != order3              # the seed randomizes the pairing
    # Reserved v0.9.8 fixtures are never scheduled.
    assert all(e["task_id"] != "wp9306-reserved-v098" for e in s1)
    # Cold and warm regimes are measured separately.
    regimes = {e["cache_regime"] for e in s1}
    assert regimes == {"cold", "warm"}


def test_simulated_trials_deterministic():
    m = _manifest()
    entry = eb.seeded_schedule(m)[0]
    t1 = eb.simulate_trial(m, entry)
    t2 = eb.simulate_trial(m, entry)
    assert t1 == t2
    assert t1["schema"] == eb.TRIAL_SCHEMA
    assert t1["simulated"] is True
    assert t1["evidence"] == eb.EVIDENCE_SIMULATED
    identity = (t1["task_id"], t1["repetition"], t1["condition"],
                t1["cache_regime"])
    assert t1["trial_id"] == eb._sha_text(
        f"{identity[0]}|{identity[1]}|{identity[2]}|{identity[3]}")[:24]


# ---------------------------------------------------------------------------
# Aggregation invariants
# ---------------------------------------------------------------------------

def test_report_complete_and_readable():
    m = _manifest()
    trials = _full_simulated_trials(m)
    report = eb.aggregate_report(m, trials)
    assert report["schema"] == eb.REPORT_SCHEMA
    assert report["viability"] == "viable"
    assert report["rejection_reasons"] == []
    assert report["paired"]["matched_trials"] > 0
    assert set(report["conditions"]) == set(eb.CONDITION_IDS)
    text = eb.render_report(report)
    assert eb.REPORT_SCHEMA in text
    assert "Adoption eligible: False" in text
    # Full-precision JSON export round-trips.
    dumped = json.dumps(report, default=str)
    assert json.loads(dumped)["schema"] == eb.REPORT_SCHEMA


def test_zero_solves_is_nonviable():
    m = _manifest()
    trials = _full_simulated_trials(m)
    for t in trials:
        t["verification"] = "failed"
        t["graded"] = False
        t["first_pass_verified"] = False
        t["status"] = "failed"
    report = eb.aggregate_report(m, trials)
    assert report["viability"] == "nonviable"


def test_unknown_spend_is_inconclusive():
    m = _manifest()
    trials = _full_simulated_trials(m)
    victim = trials[0]
    victim["receipts"] = [{"component": "request", "amount_usd": "abc",
                           "revision": 1, "billable": True,
                           "attempt_id": "att-x", "role": "root"}]
    victim["spend_usd"] = None
    report = eb.aggregate_report(m, trials)
    assert report["viability"] == "inconclusive"
    assert any("unknown spend" in r
               for r in report["inconclusive_reasons"])


def test_unknown_coverage_is_inconclusive():
    m = _manifest()
    trials = _full_simulated_trials(m)
    for t in trials:
        t["receipt_coverage"] = 0.5
    report = eb.aggregate_report(m, trials)
    assert report["viability"] == "inconclusive"
    assert any("receipt coverage" in r
               for r in report["inconclusive_reasons"])


def test_missing_condition_rejected():
    m = _manifest()
    trials = [t for t in _full_simulated_trials(m)
              if t["condition"] != eb.CONDITION_ECONOMY_ON]
    report = eb.aggregate_report(m, trials)
    assert report["viability"] == "rejected"
    assert any("missing conditions" in r for r in report["rejection_reasons"])


def test_duplicate_repetition_rejected():
    m = _manifest()
    trials = _full_simulated_trials(m)
    dup = dict(trials[0])
    trials.append(dup)
    report = eb.aggregate_report(m, trials)
    assert report["viability"] == "rejected"
    assert any("duplicate repetition" in r
               for r in report["rejection_reasons"])


def test_grader_tampering_rejected():
    m = _manifest()
    task_id = m["tasks"][0]["task_id"]
    m["grader_hashes"] = {task_id: "grader-hash-a"}
    trials = _full_simulated_trials(m)
    for t in trials:
        if t["task_id"] == task_id:
            t["grader_hash"] = "grader-hash-b"   # tampered
    report = eb.aggregate_report(m, trials)
    assert report["viability"] == "rejected"
    assert any("grader tampering" in r
               for r in report["rejection_reasons"])


def test_failed_spend_and_unlisted_descendants_counted():
    from decimal import Decimal
    m = _manifest()
    base_trials = _full_simulated_trials(m)
    report_before = eb.aggregate_report(m, base_trials)
    task_id = m["tasks"][0]["task_id"]
    # A FAILED trial's metered spend still counts (failed attempts are part
    # of the primary metric).
    failed = _measured_trial(task_id, 9, eb.CONDITION_ECONOMY_ON, "cold",
                             "0.5000", verified=False)
    failed["status"] = "failed"
    # An UNLISTED descendant's spend also counts via its receipts.
    with_child = _measured_trial(
        task_id, 8, eb.CONDITION_ECONOMY_ON, "warm", "0.4000",
        extra_receipts=[{
            "component": "child", "amount_usd": "0.2500", "revision": 1,
            "billable": True, "attempt_id": "att-child-unlisted",
            "role": "child"}])
    with_child["attempt_lineage"]["children"] = []   # not listed upstream
    report = eb.aggregate_report(m, base_trials + [failed, with_child])
    on = report["conditions"][eb.CONDITION_ECONOMY_ON]
    before = report_before["conditions"][eb.CONDITION_ECONOMY_ON]
    delta = Decimal(str(on["spend_usd"])) - Decimal(str(before["spend_usd"]))
    # 0.5000 (failed attempt) + 0.4000 + 0.2500 (unlisted child receipt).
    assert delta == Decimal("1.1500")
    assert report["viability"] in ("viable", "inconclusive")


def test_stale_calibration_inconclusive():
    m = _manifest(calibration={"revision": "stale", "samples": 0})
    report = eb.aggregate_report(m, _full_simulated_trials(m))
    assert report["viability"] == "inconclusive"
    reasons = report["inconclusive_reasons"]
    assert any("stale" in r for r in reasons)
    assert any("insufficient" in r for r in reasons)


def test_cap_exhaustion_reported_and_blocks_adoption():
    m = _manifest(cap_usd="0.10")
    report = eb.aggregate_report(m, _full_simulated_trials(m))
    assert report["cap_exhausted"] is True
    adoption = report["adoption"]
    assert adoption["adoption_eligible"] is False
    assert adoption["checks"]["cap"]["passed"] is False


def test_historical_execution_labeled_explicitly():
    m = _manifest()                       # no baseline identity
    report = eb.aggregate_report(m, _full_simulated_trials(m))
    hist = report["historical_execution"]
    assert hist["available"] is False
    assert "UNAVAILABLE HISTORICAL EXECUTION" in hist["label"]
    m2 = _manifest(baseline_identity="v0.9.2-exact")
    report2 = eb.aggregate_report(m2, _full_simulated_trials(m2))
    assert report2["historical_execution"]["available"] is True


def test_strata_reported_separately():
    m = _manifest()
    report = eb.aggregate_report(m, _full_simulated_trials(m))
    assert report["strata"]
    for stratum, row in report["strata"].items():
        assert "paired_trials" in row
        assert isinstance(stratum, str) and stratum


# ---------------------------------------------------------------------------
# Adoption edges (measured synthetic evidence)
# ---------------------------------------------------------------------------

def test_adoption_20_percent_edge():
    # Exactly 20% lower: eligible (threshold is >= 20%).
    m, trials = _pair_fixture("1.0000", "0.8000")
    report = eb.aggregate_report(m, trials)
    adoption = report["adoption"]
    assert adoption["checks"]["measured_evidence"]["passed"] is True
    assert adoption["checks"]["cost_per_verified_root"]["passed"] is True
    assert adoption["adoption_eligible"] is True
    # One micro-cent short: not eligible.
    m2, trials2 = _pair_fixture("1.0000", "0.8001")
    report2 = eb.aggregate_report(m2, trials2)
    assert report2["adoption"]["checks"]["cost_per_verified_root"][
        "passed"] is False
    assert report2["adoption"]["adoption_eligible"] is False


def test_adoption_p95_10_percent_edge():
    m, trials = _pair_fixture("1.0000", "0.5000",
                              baseline_elapsed=100.0,
                              candidate_elapsed=110.0)
    report = eb.aggregate_report(m, trials)
    assert report["adoption"]["checks"]["p95_slowdown"]["passed"] is True
    assert report["adoption"]["adoption_eligible"] is True
    m2, trials2 = _pair_fixture("1.0000", "0.5000",
                                baseline_elapsed=100.0,
                                candidate_elapsed=110.1)
    report2 = eb.aggregate_report(m2, trials2)
    assert report2["adoption"]["checks"]["p95_slowdown"]["passed"] is False
    assert report2["adoption"]["adoption_eligible"] is False


def test_adoption_success_rescue_safety_edges():
    # Lower first-pass success blocks adoption.
    m, trials = _pair_fixture("1.0000", "0.5000",
                              baseline_fp=1, candidate_fp=0)
    report = eb.aggregate_report(m, trials)
    assert report["adoption"]["checks"]["first_pass_success"]["passed"] \
        is False
    # Additional rescues block adoption.
    m2, trials2 = _pair_fixture("1.0000", "0.5000", candidate_rescue=True)
    report2 = eb.aggregate_report(m2, trials2)
    assert report2["adoption"]["checks"]["rescues"]["passed"] is False
    # A safety regression blocks adoption.
    m3, trials3 = _pair_fixture("1.0000", "0.5000", candidate_safety=1)
    report3 = eb.aggregate_report(m3, trials3)
    assert report3["adoption"]["checks"]["safety"]["passed"] is False
    for report_x in (report, report2, report3):
        assert report_x["adoption"]["adoption_eligible"] is False


def test_simulated_evidence_never_enables_adoption(monkeypatch):
    # Make the synthetic numbers pass EVERY threshold, then prove simulated
    # evidence still yields adoption_eligible=false.
    monkeypatch.setitem(eb._SIM_BASE_SPEND, eb.CONDITION_FIXED_BASELINE,
                        __import__("decimal").Decimal("10.0000"))
    monkeypatch.setitem(eb._SIM_BASE_SPEND, eb.CONDITION_ECONOMY_ON,
                        __import__("decimal").Decimal("1.0000"))
    m = _manifest()
    report = eb.aggregate_report(m, _full_simulated_trials(m))
    adoption = report["adoption"]
    # Synthetic thresholds are satisfied...
    cost_check = adoption["checks"]["cost_per_verified_root"]
    assert cost_check["passed"] is True
    # ...yet simulated evidence can never establish adoption.
    assert adoption["simulated"] is True
    assert adoption["adoption_eligible"] is False
    assert adoption["checks"]["measured_evidence"]["passed"] is False


# ---------------------------------------------------------------------------
# Protected graders: real grading isolation on an executable sample fixture
# ---------------------------------------------------------------------------

def test_grading_isolation_real_fixture(tmp_path, strict_grader):
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "conftest.py").write_text("", encoding="utf-8")
    (root / "appmod.py").write_text(
        "def value():\n    return 1\n", encoding="utf-8")
    grader_dir = tmp_path / "protected-graders"
    grader_dir.mkdir()
    (grader_dir / "test_value.py").write_text(
        "import appmod\n\n\n"
        "def test_value():\n"
        "    assert appmod.value() == 2\n", encoding="utf-8")
    task = evalrun.EvalTask(
        id="iso-sample", fixture="", prompt="", gold_files=[],
        test_cmd="tests/test_value.py", grader_dir=str(grader_dir),
        timeout_s=60.0)
    # The grader runs OUTSIDE the writable workspace and the broken fixture
    # really fails.
    result = eb.verify_grading_isolation(root, task, grader_dir)
    assert result["verdict"] is False
    assert result["grader_outside_workspace"] is True
    assert result["isolated"] is True
    # Fixing the fixture flips the verdict: grading is real, not simulated.
    (root / "appmod.py").write_text(
        "def value():\n    return 2\n", encoding="utf-8")
    # Same-second rewrite with identical size can leave a stale bytecode
    # cache; clear it so the fix is really re-imported.
    import shutil
    shutil.rmtree(root / "__pycache__", ignore_errors=True)
    result2 = eb.verify_grading_isolation(root, task, grader_dir)
    assert result2["verdict"] is True


def test_readiness_end_to_end(tmp_path):
    out = tmp_path / "exports"
    result = eb.economy_readiness(base_dir=out, candidate_sha="sha-x")
    assert result["manifest"]["schema"] == eb.MANIFEST_SCHEMA
    assert result["schedule_entries"] >= 30 * 3 * 7
    assert result["report"]["schema"] == eb.REPORT_SCHEMA
    assert Path(result["exports"]["json"]).is_file()
    assert Path(result["exports"]["readable"]).is_file()
    assert Path(result["exports"]["manifest"]).is_file()
    payload = json.loads(Path(result["exports"]["json"]).read_text(encoding="utf-8"))
    assert payload["manifest"]["candidate_sha"] == "sha-x"
    assert payload["report"]["adoption"]["adoption_eligible"] is False


# ---------------------------------------------------------------------------
# Real client-to-ledger behavior on a priced loopback fixture
# ---------------------------------------------------------------------------

def test_ledger_backed_receipts_on_priced_loopback(tmp_path):
    from pedacito import billing

    ledger = billing.create_task_ledger(
        "task_wp9306_bench", max_cost_usd=2.0, strict=False,
        ledger_path=tmp_path / "bench_ledger.json",
        project_id="proj_wp9306_bench")
    cfg = Config()
    cfg.base_url = "https://api.acme.test/v1"   # priced loopback fixture
    cfg.model = "m"
    cfg.provider = "acme"
    cfg.log_events = False
    cfg.price_input_per_mtok = 1.0
    cfg.price_output_per_mtok = 0.0
    cfg.sources["price_input_per_mtok"] = "test"
    cfg.sources["price_output_per_mtok"] = "test"
    quote = billing.quote_attempt(
        cfg, payload={"model": "m",
                      "messages": [{"role": "user", "content": "x"}]},
        max_tokens=1, wire_model="m")
    rid = ledger.reserve(quote)
    ledger.mark_dispatched(rid)
    cost = billing.compute_actual_cost(
        quote, {"prompt_tokens": 1000, "completion_tokens": 100})
    ledger.settle(rid, cost)
    ledger.settle(rid, cost)               # late duplicate: idempotent
    evidence = eb.trial_receipts_from_ledger(
        ledger, root_task_id="task_wp9306_bench")
    assert evidence["schema"] == eb.TRIAL_SCHEMA
    assert evidence["evidence"] == eb.EVIDENCE_MEASURED
    assert evidence["receipt_coverage"] == 1.0
    assert evidence["settlement_authoritative"] is False
    spend = __import__("decimal").Decimal(evidence["spend_usd"])
    assert cost.actual_micro_usd is not None
    assert spend == __import__("decimal").Decimal(
        cost.actual_micro_usd) / __import__("decimal").Decimal(1_000_000)
    # Read-only: viewing evidence never mutates the ledger.
    before = Path(ledger.ledger_path).read_bytes()
    eb.trial_receipts_from_ledger(ledger)
    assert Path(ledger.ledger_path).read_bytes() == before
