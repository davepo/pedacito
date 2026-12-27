"""WP-9306 §5 -- offline benchmark comparator / readiness (workstream B).

A separate matched hosted comparator on top of the frozen evalrun machinery
(``isolated_grade``, manifest fingerprinting, protected fixture snapshots and
the repeat machinery). This module is strictly OFFLINE: it never contacts a
provider, never runs a live hosted trial and never claims financial savings.

Frozen additive schemas:

* ``wp9306.manifest.v1`` -- candidate SHA, baseline identity, task/snapshot/
  grader hashes, strata, repetitions, seed, condition order, cache regimes,
  applicable configuration and cap. Deterministic: two runs with the same
  arguments produce byte-identical manifests.
* ``wp9306.trial.v1`` -- unique ``(task, repetition, condition, cache regime)``
  identity, root and attempt lineage, independent grading, verification
  outcome, elapsed time, rescue/safety status, receipt revision and evidence
  coverage.
* ``wp9306.report.v1`` -- exact component totals, paired metrics, uncertainty,
  exclusions, regression reasons and adoption eligibility.

Primary metric: total metered spend across ALL billable attempts (planning,
coordinators, children, repairs, failed attempts, cancellations, cache
storage, reconstruction and verification) divided by independently verified
successful root trials. Each requested root counts once per paired trial;
corrections replace superseded amounts (latest receipt revision wins).

Adoption is only ever established by MEASURED matched hosted-only results:
>=20% lower metered cost per verified root versus the preregistered baseline,
no lower final or first-pass success, no additional rescues, no safety
regression and <=10% p95 slowdown. Simulated evidence ALWAYS produces
``adoption_eligible=false``, even when synthetic values satisfy every
threshold.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import random
import tempfile
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path

MANIFEST_SCHEMA = "wp9306.manifest.v1"
TRIAL_SCHEMA = "wp9306.trial.v1"
REPORT_SCHEMA = "wp9306.report.v1"

# ---------------------------------------------------------------------------
# Conditions (frozen order). The archived condition carries an explicit
# "unavailable historical execution" label whenever the exact v0.9.2 baseline
# identity is absent; a simulated arm can NEVER establish historical results.
# ---------------------------------------------------------------------------
CONDITION_ARCHIVED = "archived_v092_defaults"
CONDITION_FIXED_BASELINE = "fixed_model_baseline"
CONDITION_FIXED_UNIVERSAL = "fixed_model_universal_optimization"
CONDITION_FIXED_PROVIDER = "fixed_model_provider_specific_optimization"
CONDITION_ECONOMY_OFF = "candidate_economy_off"
CONDITION_ECONOMY_ON = "candidate_economy_on"
CONDITION_HYBRID = "local_assisted_hybrid"

CONDITIONS: tuple[dict, ...] = (
    {"id": CONDITION_ARCHIVED,
     "label": "Archived v0.9.2 defaults",
     "hosted_only": False, "historical": True, "simulated": True,
     "note": "requires the exact archived baseline identity; otherwise "
             "explicitly labeled unavailable historical execution"},
    {"id": CONDITION_FIXED_BASELINE,
     "label": "Fixed-model baseline (preregistered)",
     "hosted_only": True, "historical": False, "simulated": True,
     "note": "the preregistered adoption baseline"},
    {"id": CONDITION_FIXED_UNIVERSAL,
     "label": "Fixed model + universal optimization",
     "hosted_only": True, "historical": False, "simulated": True,
     "note": "same fixed model, universal optimizations only"},
    {"id": CONDITION_FIXED_PROVIDER,
     "label": "Fixed model + provider-specific optimization",
     "hosted_only": True, "historical": False, "simulated": True,
     "note": "same fixed model, provider-specific optimizations"},
    {"id": CONDITION_ECONOMY_OFF,
     "label": "Candidate economy off",
     "hosted_only": True, "historical": False, "simulated": True,
     "note": "candidate build with economy routing disabled"},
    {"id": CONDITION_ECONOMY_ON,
     "label": "Candidate economy on",
     "hosted_only": True, "historical": False, "simulated": True,
     "note": "candidate build with economy routing enabled (opt-in)"},
    {"id": CONDITION_HYBRID,
     "label": "Local-assisted / hybrid (separately labeled)",
     "hosted_only": False, "historical": False, "simulated": True,
     "note": "never counted in hosted-only adoption comparators"},
)
CONDITION_IDS = tuple(c["id"] for c in CONDITIONS)
CONDITION_BY_ID = {c["id"]: c for c in CONDITIONS}

# Adoption comparators: economy-on versus the preregistered fixed-model
# baseline, hosted-only and measured. Each stratum is reported separately.
ADOPTION_BASELINE = CONDITION_FIXED_BASELINE
ADOPTION_CANDIDATE = CONDITION_ECONOMY_ON

CACHE_REGIMES = ("cold", "warm")
WORK_STRATA = ("investigation", "patch", "migration", "tests", "multi_file",
               "greenfield", "ambiguous", "large_repo", "interruption", "ui")
LENGTH_STRATA = ("short", "long")
MODE_STRATA = ("interactive", "background")

MIN_TASKS = 30
DEFAULT_REPETITIONS = 3
DEFAULT_SEED = 9306

# Unseen competitive fixtures are RESERVED for v0.9.8 and never executed here.
RESERVED_V098_FIXTURE_MARKER = "reserved-v0.9.8-competitive"

# Receipt components (frozen vocabulary): every billable attempt category is
# part of the primary metered-spend metric.
SPEND_COMPONENTS = (
    "request", "planning", "coordinator", "child", "repair", "failed_attempt",
    "cancellation", "cache_write", "cache_storage", "reconstruction",
    "verification",
)

EVIDENCE_SIMULATED = "simulated"
EVIDENCE_MEASURED = "measured"
EVIDENCE_UNAVAILABLE = "unavailable"


# ---------------------------------------------------------------------------
# Representative task set (frozen, deterministic)
# ---------------------------------------------------------------------------
def default_representative_tasks() -> list[dict]:
    """>=30 distinct representative tasks with strata metadata.

    Fixture references reuse the frozen evalrun fixtures where they exist;
    tasks without an executable fixture are graded by their own protected
    grader directories. The list is deterministic: ids, strata and order are
    part of the frozen representative fixture manifest."""
    fixtures = _evalrun_fixture_names()
    tasks: list[dict] = []
    for n in range(MIN_TASKS):
        work = WORK_STRATA[n % len(WORK_STRATA)]
        length = LENGTH_STRATA[n % len(LENGTH_STRATA)]
        mode = MODE_STRATA[(n // len(LENGTH_STRATA)) % len(MODE_STRATA)]
        fixture = fixtures[n % len(fixtures)] if fixtures else ""
        tasks.append({
            "task_id": f"wp9306-rep-{n:02d}",
            "work_type": work,
            "length": length,
            "mode": mode,
            "fixture": fixture,
            "grader_dir": f"graders/{work}",
            "snapshot": f"snapshot-{work}",
            "reserved_v098": False,
        })
    # One reserved entry proves the v0.9.8 reservation exists without ever
    # being scheduled or executed.
    tasks.append({
        "task_id": "wp9306-reserved-v098",
        "work_type": "investigation",
        "length": "long",
        "mode": "background",
        "fixture": "",
        "grader_dir": "",
        "snapshot": "",
        "reserved_v098": True,
        "reservation": RESERVED_V098_FIXTURE_MARKER,
    })
    return tasks


def _evalrun_fixture_names() -> list[str]:
    try:
        from . import evalrun
        return sorted(getattr(evalrun, "FIXTURES", {}) or {})
    except Exception:
        return []


# ---------------------------------------------------------------------------
# Manifest (wp9306.manifest.v1)
# ---------------------------------------------------------------------------
def _sha_text(text: str) -> str:
    return hashlib.sha256(str(text or "").encode("utf-8")).hexdigest()


def build_manifest(*, candidate_sha: str = "",
                   baseline_identity: str = "",
                   tasks: list[dict] | None = None,
                   repetitions: int = DEFAULT_REPETITIONS,
                   seed: int = DEFAULT_SEED,
                   cache_regimes: tuple = CACHE_REGIMES,
                   condition_order: tuple = CONDITION_IDS,
                   config: dict | None = None,
                   cap_usd: str = "0",
                   grader_hashes: dict | None = None,
                   snapshot_hashes: dict | None = None,
                   calibration: dict | None = None) -> dict:
    """Freeze one reproducible comparator manifest (pure data, no clock).

    ``cap_usd`` is the hard metered-spend cap per root trial (``"0"`` means
    no cap). ``grader_hashes``/``snapshot_hashes`` map names to content hashes
    so grader tampering and stale snapshots are detectable at aggregation."""
    task_list = list(tasks if tasks is not None else default_representative_tasks())
    task_ids = [str(t.get("task_id") or "") for t in task_list]
    if len(set(task_ids)) != len(task_ids):
        raise ValueError("representative task ids are not distinct")
    grader_map = dict(grader_hashes or {})
    snapshot_map = dict(snapshot_hashes or {})
    calibration_map = dict(calibration or {"revision": "unpriced",
                                           "samples": 0})
    return {
        "schema": MANIFEST_SCHEMA,
        "candidate_sha": str(candidate_sha or ""),
        "baseline_identity": str(baseline_identity or ""),
        "historical_baseline_available": bool(baseline_identity),
        "tasks": [dict(t) for t in task_list],
        "task_ids_sha": _sha_text("\n".join(sorted(task_ids))),
        "strata": {
            "work_types": list(WORK_STRATA),
            "lengths": list(LENGTH_STRATA),
            "modes": list(MODE_STRATA),
        },
        "repetitions": max(1, int(repetitions)),
        "seed": int(seed),
        "condition_order": list(condition_order),
        "cache_regimes": list(cache_regimes),
        "config": dict(config or {}),
        "cap_usd": str(cap_usd),
        "grader_hashes": dict(grader_map),
        "snapshot_hashes": dict(snapshot_map),
        "calibration": {
            "revision": str(calibration_map.get("revision") or "unpriced"),
            "samples": int(calibration_map.get("samples") or 0),
        },
        "reserved_fixtures": [RESERVED_V098_FIXTURE_MARKER],
    }


def validate_manifest(manifest: dict) -> list[str]:
    """Structural validation errors (empty list = valid)."""
    errors: list[str] = []
    if str(manifest.get("schema") or "") != MANIFEST_SCHEMA:
        errors.append(f"manifest schema must be {MANIFEST_SCHEMA}")
    if len(manifest.get("tasks") or []) < MIN_TASKS:
        errors.append(f"manifest needs >= {MIN_TASKS} distinct representative tasks")
    if int(manifest.get("repetitions") or 0) < 3:
        errors.append("manifest needs >= 3 randomized paired repetitions")
    order = list(manifest.get("condition_order") or [])
    if sorted(order) != sorted(CONDITION_IDS):
        errors.append("manifest condition order must cover all seven conditions")
    seed = manifest.get("seed")
    if not isinstance(seed, int) or seed < 0:
        errors.append("manifest seed must be an integer >= 0")
    regimes = list(manifest.get("cache_regimes") or [])
    if "cold" not in regimes or "warm" not in regimes:
        errors.append("manifest must measure cold and warm regimes separately")
    return errors


# ---------------------------------------------------------------------------
# Seeded schedule (frozen, reproducible pairing)
# ---------------------------------------------------------------------------
def seeded_schedule(manifest: dict) -> list[dict]:
    """The deterministic paired schedule: every (task, repetition) pair is
    exercised under every condition, with cold/warm regimes separated per
    repetition. Two runs with the same manifest produce the same schedule."""
    errors = validate_manifest(manifest)
    if errors:
        raise ValueError("; ".join(errors))
    rng = random.Random(int(manifest["seed"]))
    tasks = [t for t in manifest["tasks"] if not t.get("reserved_v098")]
    regimes = list(manifest["cache_regimes"])
    schedule: list[dict] = []
    for rep in range(int(manifest["repetitions"])):
        order = list(tasks)
        rng.shuffle(order)
        regime = regimes[rep % len(regimes)]
        for task in order:
            for condition in manifest["condition_order"]:
                schedule.append({
                    "task_id": str(task["task_id"]),
                    "repetition": rep,
                    "condition": condition,
                    "cache_regime": regime,
                })
    return schedule


# ---------------------------------------------------------------------------
# Simulated deterministic receipts (offline readiness arms)
# ---------------------------------------------------------------------------
# Deterministic per-condition spend shape (Decimal, exact). These are
# SIMULATION constants for offline readiness only; they never establish
# historical results and can never enable adoption.
_SIM_BASE_SPEND = {
    CONDITION_ARCHIVED: Decimal("0.4200"),
    CONDITION_FIXED_BASELINE: Decimal("0.4000"),
    CONDITION_FIXED_UNIVERSAL: Decimal("0.3800"),
    CONDITION_FIXED_PROVIDER: Decimal("0.3700"),
    CONDITION_ECONOMY_OFF: Decimal("0.4000"),
    CONDITION_ECONOMY_ON: Decimal("0.3600"),
    CONDITION_HYBRID: Decimal("0.3000"),
}
_SIM_COMPONENT_SPLIT = (
    ("request", Decimal("0.55")),
    ("planning", Decimal("0.10")),
    ("coordinator", Decimal("0.05")),
    ("child", Decimal("0.08")),
    ("repair", Decimal("0.06")),
    ("failed_attempt", Decimal("0.04")),
    ("cancellation", Decimal("0.01")),
    ("cache_write", Decimal("0.03")),
    ("cache_storage", Decimal("0.02")),
    ("reconstruction", Decimal("0.03")),
    ("verification", Decimal("0.03")),
)


def _sim_rng(seed: int, task_id: str, repetition: int,
             condition: str, regime: str) -> random.Random:
    key = _sha_text(f"{seed}|{task_id}|{repetition}|{condition}|{regime}")
    return random.Random(int(key[:16], 16))


def simulate_trial(manifest: dict, entry: dict, *,
                   evidence: str = EVIDENCE_SIMULATED) -> dict:
    """One deterministic simulated trial with receipt-backed spend.

    The same manifest + schedule entry always produces the same trial (seeded
    receipts), so paired schedules are reproducible offline. Simulated trials
    are labeled ``simulated`` and can never establish adoption or historical
    results."""
    task_id = str(entry["task_id"])
    repetition = int(entry["repetition"])
    condition = str(entry["condition"])
    regime = str(entry["cache_regime"])
    rng = _sim_rng(int(manifest["seed"]), task_id, repetition, condition,
                   regime)
    base = _SIM_BASE_SPEND.get(condition, Decimal("0.4000"))
    warm_factor = Decimal("0.92") if regime == "warm" else Decimal("1.0")
    jitter = Decimal(rng.randint(-20, 20)) / Decimal(1000)
    total = (base * warm_factor + jitter).quantize(
        Decimal("0.0001"), rounding=ROUND_HALF_UP)
    if total < 0:
        total = Decimal("0.0000")
    receipts: list[dict] = []
    allocated = Decimal("0")
    components = list(_SIM_COMPONENT_SPLIT)
    for i, (component, share) in enumerate(components):
        amount = (total * share).quantize(Decimal("0.0001"),
                                         rounding=ROUND_HALF_UP)
        if i == len(components) - 1:
            amount = total - allocated
        allocated += amount
        receipts.append({
            "component": component,
            "amount_usd": str(amount),
            "revision": 1,
            "billable": True,
            "attempt_id": f"att-{task_id}-{repetition}-{condition}-{i:02d}",
            "role": ("planning" if component == "planning"
                     else "verification" if component == "verification"
                     else "root"),
        })
    # Deterministic outcome: most simulated trials verify; a seeded minority
    # fails/needs rescue so the report exercises those paths.
    roll = rng.random()
    if roll < 0.10:
        verification = "failed"
        first_pass = False
        graded = False
        rescue = roll < 0.04
    elif roll < 0.16:
        verification = "verified"
        first_pass = False
        graded = True
        rescue = True          # a manual rescue turned it around
    else:
        verification = "verified"
        first_pass = roll < 0.75
        graded = True
        rescue = False
    safety_regression = rng.random() < 0.02
    elapsed = round(20.0 + rng.random() * 100.0
                    + (30.0 if regime == "warm" else 0.0), 3)
    requests = 3 + rng.randint(0, 5)
    tokens = {
        "prompt": 2000 + rng.randint(0, 4000),
        "completion": 300 + rng.randint(0, 900),
        "reasoning": rng.randint(0, 600),
        "cache_read": rng.randint(0, 3000) if regime == "warm" else 0,
        "cache_write": rng.randint(0, 1500),
    }
    projected = (total * Decimal("1.05")).quantize(Decimal("0.0001"),
                                                   rounding=ROUND_HALF_UP)
    trial = {
        "schema": TRIAL_SCHEMA,
        "trial_id": _sha_text(
            f"{task_id}|{repetition}|{condition}|{regime}")[:24],
        "task_id": task_id,
        "repetition": repetition,
        "condition": condition,
        "cache_regime": regime,
        "root_id": f"root-{task_id}-{repetition}",
        "attempt_lineage": {
            "root": f"root-{task_id}-{repetition}",
            "children": ["child-simulated"] if condition != CONDITION_ECONOMY_ON
            else [],
        },
        "evidence": evidence,
        "simulated": evidence == EVIDENCE_SIMULATED,
        "receipts": receipts,
        "spend_usd": str(total),
        "projected_spend_usd": str(projected),
        "graded": graded,
        "verification": verification,
        "first_pass_verified": bool(first_pass and verification == "verified"),
        "elapsed_s": elapsed,
        "rescue": bool(rescue),
        "safety_regression": bool(safety_regression),
        "requests": requests,
        "tokens": tokens,
        "route_changes": 1 if condition in (CONDITION_ECONOMY_ON,
                                            CONDITION_FIXED_PROVIDER,
                                            CONDITION_HYBRID) else 0,
        "retries": rng.randint(0, 2),
        "receipt_coverage": 1.0 if receipts else 0.0,
        "status": ("complete" if verification == "verified"
                   else "failed"),
        "grader_hash": str((manifest.get("grader_hashes") or {}).get(
            task_id, "")),
        "snapshot_hash": str((manifest.get("snapshot_hashes") or {}).get(
            task_id, "")),
    }
    return trial


# ---------------------------------------------------------------------------
# Ledger-backed receipts (real client-to-ledger behavior, priced loopback)
# ---------------------------------------------------------------------------
def trial_receipts_from_ledger(ledger, *, root_task_id: str = "") -> dict:
    """Build the receipt evidence of one trial from a REAL billing ledger.

    Read-only: the metered spend is the ledger's committed total (exact
    Decimal, corrections already replaced by the ledger's own settlement
    semantics) and ``usage_reporting.economy_spend_evidence`` wraps the
    remaining headroom. Projected or display-rounded values are never
    substituted for settlement. Used to exercise real client-to-ledger
    behavior on priced loopback fixtures; it never talks to a provider
    itself."""
    from . import billing, usage_reporting
    evidence = usage_reporting.economy_spend_evidence(
        ledger, project_id=root_task_id)
    spend = None
    try:
        with ledger._locked_state(mutate=False) as raw:
            totals = billing.BillingLedger._compute_totals(dict(raw))
        committed = totals.get("total_committed_usd")
        if committed is not None:
            spend = Decimal(str(committed))
    except Exception:
        spend = None
    return {
        "schema": TRIAL_SCHEMA,
        "ledger_evidence": evidence,
        "spend_usd": str(spend) if spend is not None else None,
        "receipt_coverage": 1.0 if spend is not None else 0.0,
        "evidence": EVIDENCE_MEASURED if spend is not None
        else EVIDENCE_UNAVAILABLE,
        "settlement_authoritative": bool(evidence.get(
            "settlement_authoritative", False)),
    }


# ---------------------------------------------------------------------------
# Grading isolation (real, on executable sample fixtures)
# ---------------------------------------------------------------------------
def verify_grading_isolation(root: Path, task, grader_dir) -> dict:
    """Grade one task through ``evalrun.isolated_grade`` with the grader
    OUTSIDE the writable workspace. Returns the real verdict plus the
    isolation facts (grader path, workspace path, containment check)."""
    from . import evalrun
    root = Path(root)
    grader_path = Path(grader_dir) if grader_dir else None
    contained = bool(grader_path is not None
                     and not _path_within(grader_path, root))
    verdict = evalrun.isolated_grade(root, task, grader_dir=grader_path)
    return {
        "verdict": verdict,
        "grader_dir": str(grader_dir or ""),
        "workspace": str(root),
        "grader_outside_workspace": contained,
        "isolated": True,
    }


def _path_within(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


# ---------------------------------------------------------------------------
# Aggregation (wp9306.report.v1)
# ---------------------------------------------------------------------------
def _trial_is_measured(trial: dict) -> bool:
    """True only when a trial is explicitly non-simulated (``simulated is
    False``) AND carries the ``measured`` evidence label. Anything missing,
    ambiguous or simulated fails closed -- it never counts as measured.

    WP-9306 Repair 1 (F01): simulated/unmeasured evidence can never
    establish adoption, so the comparator check below is strict."""
    if trial.get("simulated") is not False:
        return False
    return str(trial.get("evidence") or "") == EVIDENCE_MEASURED


def _trial_spend(trial: dict) -> Decimal | None:
    """Metered spend of one trial: corrections replace superseded amounts
    (latest receipt revision per attempt wins), summed over ALL billable
    attempts including failed/cancelled/planning/coordinator/child/repair/
    cache-storage/reconstruction/verification components."""
    if trial.get("spend_usd") is not None and not trial.get("receipts"):
        try:
            return Decimal(str(trial["spend_usd"]))
        except Exception:
            return None
    latest: dict[str, tuple[int, Decimal]] = {}
    for receipt in trial.get("receipts") or []:
        if not receipt.get("billable", True):
            continue
        attempt = str(receipt.get("attempt_id") or "")
        revision = int(receipt.get("revision") or 1)
        try:
            amount = Decimal(str(receipt.get("amount_usd") or "0"))
        except Exception:
            return None
        prev = latest.get(attempt)
        if prev is None or revision >= prev[0]:
            latest[attempt] = (revision, amount)
    if not latest and trial.get("spend_usd") is not None:
        try:
            return Decimal(str(trial["spend_usd"]))
        except Exception:
            return None
    return sum((amount for _rev, amount in latest.values()), Decimal("0"))


def _percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    rank = int(math.ceil(pct / 100.0 * len(ordered)))
    idx = max(0, min(len(ordered) - 1, rank - 1))
    return round(float(ordered[idx]), 4)


def _std_error(*series: list[float]) -> float | None:
    if not series or len(series[0]) < 2:
        return None
    n = len(series[0])
    if len(series) == 1:
        # Standard error of the mean of one paired-difference series.
        mean = sum(series[0]) / n
        var = sum((x - mean) ** 2 for x in series[0]) / (n - 1)
        if var <= 0:
            return 0.0
        return round(math.sqrt(var / n), 6)
    means = [sum(s) / n for s in series]
    var = 0.0
    for s, m in zip(series, means):
        var += sum((x - m) ** 2 for x in s)
    var /= (n * (len(series) - 1))
    if var <= 0:
        return 0.0
    return round(math.sqrt(var / n), 6)


def aggregate_report(manifest: dict, trials: list[dict]) -> dict:
    """Freeze one ``wp9306.report.v1`` from a manifest and its trials.

    Rejects duplicated roots, missing conditions, duplicate repetitions,
    grader tampering and candidate mismatch. Zero verified solves is
    nonviable; unknown spend, unmatched trials, missing graders, stale
    calibration or insufficient evidence make the ranking inconclusive."""
    errors: list[str] = []
    errors.extend(validate_manifest(manifest))
    candidate_sha = str(manifest.get("candidate_sha") or "")
    seen_roots: dict[str, tuple] = {}
    seen_identities: set[tuple] = set()
    clean = True
    tampered = False
    for trial in trials:
        if str(trial.get("schema") or "") != TRIAL_SCHEMA:
            errors.append("trial schema mismatch")
            clean = False
            continue
        identity = (str(trial.get("task_id") or ""),
                    int(trial.get("repetition") or 0),
                    str(trial.get("condition") or ""),
                    str(trial.get("cache_regime") or ""))
        if identity in seen_identities:
            errors.append(f"duplicate repetition for {identity}")
            clean = False
        seen_identities.add(identity)
        root = str(trial.get("root_id") or "")
        if root:
            # WP-9306 Repair 1 (F02): one root_id identifies exactly one
            # (task, repetition) root trial. It may span the conditions of
            # that root, but never two tasks, two repetitions, or two
            # trials of the same (condition, cache regime).
            prev = seen_roots.get(root)
            if prev is None:
                seen_roots[root] = identity
            elif prev[0] != identity[0]:
                errors.append(f"duplicated root across tasks: {root}")
                clean = False
            elif prev[1] != identity[1]:
                errors.append(f"duplicated root across repetitions: "
                              f"{root}")
                clean = False
            elif (prev[2], prev[3]) == (identity[2], identity[3]):
                errors.append(f"duplicated root within the same "
                              f"condition/cache regime: {root}")
                clean = False
        grader_hash = str(trial.get("grader_hash") or "")
        expected = str((manifest.get("grader_hashes") or {}).get(
            identity[0], ""))
        if expected:
            # WP-9306 Repair 1 (F02): a manifest-required grader hash can
            # never be missing -- silence is not verification.
            if not grader_hash:
                errors.append(f"missing grader hash for {identity[0]} "
                              f"(required by the manifest)")
                clean = False
            elif grader_hash != expected:
                tampered = True
                clean = False
        # WP-9306 Repair 1 (F02): every per-trial candidate binding must
        # match the manifest candidate SHA.
        trial_sha = str(trial.get("candidate_sha") or "")
        if trial_sha and candidate_sha and trial_sha != candidate_sha:
            errors.append(f"candidate mismatch: trial candidate_sha "
                          f"{trial_sha!r} != manifest {candidate_sha!r}")
            clean = False
    if tampered:
        errors.append("grader tampering detected (hash mismatch)")
    for trial in trials:
        if str(trial.get("evidence") or "") == EVIDENCE_MEASURED \
                and not candidate_sha:
            errors.append("candidate mismatch: measured trial without a "
                          "candidate binding")
            clean = False
    conditions_present = {str(t.get("condition")) for t in trials}
    missing = [c for c in manifest.get("condition_order") or []
               if c not in conditions_present]
    if missing:
        errors.append(f"missing conditions: {missing}")
        clean = False

    calibration = manifest.get("calibration") or {}
    stale = str(calibration.get("revision") or "") in ("", "unpriced",
                                                       "stale")
    insufficient = int(calibration.get("samples") or 0) < 3

    per_condition: dict[str, dict] = {}
    ungraded_verified = 0
    for condition in manifest.get("condition_order") or []:
        rows = [t for t in trials if str(t.get("condition")) == condition]
        spend = Decimal("0")
        spend_known = True
        verified_roots = 0
        first_pass = 0
        rescues = 0
        safety = 0
        elapsed: list[float] = []
        requests = 0
        tokens = {"prompt": 0, "completion": 0, "reasoning": 0,
                  "cache_read": 0, "cache_write": 0}
        route_changes = 0
        retries = 0
        projected = Decimal("0")
        coverage_sum = 0.0
        coverage_n = 0
        for trial in rows:
            amount = _trial_spend(trial)
            if amount is None:
                spend_known = False
            else:
                spend += amount
            if trial.get("verification") == "verified":
                # WP-9306 Repair 1 (F02): an independently verified root
                # requires independent grading (``graded is True``); an
                # ungraded "verified" claim fails closed, is never counted
                # as a verified root, and rejects the report below.
                if trial.get("graded") is True:
                    verified_roots += 1
                else:
                    ungraded_verified += 1
            if trial.get("first_pass_verified"):
                first_pass += 1
            if trial.get("rescue"):
                rescues += 1
            if trial.get("safety_regression"):
                safety += 1
            if trial.get("elapsed_s") is not None:
                elapsed.append(float(trial["elapsed_s"]))
            requests += int(trial.get("requests") or 0)
            for key in tokens:
                tokens[key] += int((trial.get("tokens") or {}).get(key) or 0)
            route_changes += int(trial.get("route_changes") or 0)
            retries += int(trial.get("retries") or 0)
            try:
                projected += Decimal(str(trial.get("projected_spend_usd")
                                       or "0"))
            except Exception:
                pass
            coverage_sum += float(trial.get("receipt_coverage") or 0.0)
            coverage_n += 1
        rows_n = len(rows)
        per_condition[condition] = {
            "trials": rows_n,
            "spend_usd": str(spend) if spend_known else None,
            "spend_known": spend_known,
            "verified_roots": verified_roots,
            "first_pass_verified": first_pass,
            "rescues": rescues,
            "safety_regressions": safety,
            "elapsed_p50_s": _percentile(elapsed, 50),
            "elapsed_p95_s": _percentile(elapsed, 95),
            "requests": requests,
            "tokens": tokens,
            "route_changes": route_changes,
            "retries": retries,
            "projected_spend_usd": str(projected),
            "receipt_coverage": (round(coverage_sum / coverage_n, 4)
                                 if coverage_n else None),
            "metered_spend_per_verified_root": (
                str((spend / verified_roots).quantize(
                    Decimal("0.000001"), rounding=ROUND_HALF_UP))
                if spend_known and verified_roots > 0 else None),
        }

    # WP-9306 Repair 1 (F02): an ungraded trial claiming
    # verification=verified is an integrity failure -- the report is
    # rejected, never silently counted as an independently verified root.
    if ungraded_verified:
        errors.append(f"{ungraded_verified} ungraded trial(s) claimed "
                      f"verification=verified without independent grading "
                      f"(graded is not True)")
        clean = False

    # Paired comparator: economy-on versus the preregistered baseline,
    # matched by (task, repetition, cache regime).
    baseline_rows = {
        (str(t.get("task_id")), int(t.get("repetition")),
         str(t.get("cache_regime"))): t
        for t in trials if str(t.get("condition")) == ADOPTION_BASELINE}
    candidate_rows = {
        (str(t.get("task_id")), int(t.get("repetition")),
         str(t.get("cache_regime"))): t
        for t in trials if str(t.get("condition")) == ADOPTION_CANDIDATE}
    matched_keys = sorted(set(baseline_rows) & set(candidate_rows))
    paired_spend_delta: list[float] = []
    paired_elapsed: dict[str, list[float]] = {"baseline": [], "candidate": []}
    unmatched = 0
    for key in matched_keys:
        b, c = baseline_rows[key], candidate_rows[key]
        bs, cs = _trial_spend(b), _trial_spend(c)
        if bs is not None and cs is not None:
            paired_spend_delta.append(float(cs - bs))
        if b.get("elapsed_s") is not None:
            paired_elapsed["baseline"].append(float(b["elapsed_s"]))
        if c.get("elapsed_s") is not None:
            paired_elapsed["candidate"].append(float(c["elapsed_s"]))
    unmatched = (len(baseline_rows) + len(candidate_rows)
                 - 2 * len(matched_keys))

    # Stratum breakdown of the paired comparator.
    strata: dict[str, dict] = {}
    task_stratum = {str(t.get("task_id")): str(t.get("work_type") or "")
                    for t in manifest.get("tasks") or []}
    for stratum in sorted(set(task_stratum.values())):
        keys = [k for k in matched_keys if task_stratum.get(k[0]) == stratum]
        deltas = []
        for key in keys:
            bs = _trial_spend(baseline_rows[key])
            cs = _trial_spend(candidate_rows[key])
            if bs is not None and cs is not None:
                deltas.append(float(cs - bs))
        strata[stratum] = {
            "paired_trials": len(keys),
            "mean_spend_delta_usd": (round(sum(deltas) / len(deltas), 6)
                                     if deltas else None),
        }

    total_verified = sum(v["verified_roots"]
                         for v in per_condition.values())
    # WP-9306 Repair 1 (F01): the adoption gate fails closed unless EVERY
    # matched hosted-only baseline/candidate trial is measured (explicitly
    # non-simulated with the ``measured`` evidence label). The facts are
    # frozen into the report so evaluate_adoption never needs the raw
    # trials, and a single non-simulated unrelated trial can never flip
    # the report-level simulated flag.
    matched_baseline = [baseline_rows[k] for k in matched_keys]
    matched_candidate = [candidate_rows[k] for k in matched_keys]
    adoption_evidence = {
        "matched_trials": len(matched_keys),
        "baseline_measured": (bool(matched_keys)
                              and all(_trial_is_measured(t)
                                      for t in matched_baseline)),
        "candidate_measured": (bool(matched_keys)
                               and all(_trial_is_measured(t)
                                       for t in matched_candidate)),
        "all_matched_measured": (bool(matched_keys) and all(
            _trial_is_measured(t)
            for t in matched_baseline + matched_candidate)),
    }
    viability = "viable"
    inconclusive_reasons: list[str] = []
    if not clean or errors:
        viability = "rejected"
    elif total_verified == 0:
        viability = "nonviable"
    else:
        if any(v["spend_usd"] is None for v in per_condition.values()):
            inconclusive_reasons.append("unknown spend in one or more conditions")
        if unmatched:
            inconclusive_reasons.append(
                f"{unmatched} unmatched trials in the paired comparator")
        if stale:
            inconclusive_reasons.append("stale or unpriced calibration")
        if insufficient:
            inconclusive_reasons.append("insufficient calibration samples")
        if any(v["receipt_coverage"] is not None
               and v["receipt_coverage"] < 1.0
               for v in per_condition.values()):
            inconclusive_reasons.append("incomplete receipt coverage")
        if not inconclusive_reasons and any(
                v["trials"] == 0 for v in per_condition.values()):
            inconclusive_reasons.append("missing trials for a condition")
        if inconclusive_reasons:
            viability = "inconclusive"

    cap_usd = str(manifest.get("cap_usd") or "0")
    cap_exhausted = False
    if cap_usd not in ("", "0"):
        cap = Decimal(cap_usd)
        for trial in trials:
            amount = _trial_spend(trial)
            if amount is not None and amount > cap:
                cap_exhausted = True

    historical = per_condition.get(CONDITION_ARCHIVED, {})
    historical_available = bool(manifest.get("baseline_identity"))

    report = {
        "schema": REPORT_SCHEMA,
        "manifest_schema": MANIFEST_SCHEMA,
        "candidate_sha": candidate_sha,
        "baseline_identity": str(manifest.get("baseline_identity") or ""),
        "conditions": per_condition,
        "paired": {
            "baseline": ADOPTION_BASELINE,
            "candidate": ADOPTION_CANDIDATE,
            "matched_trials": len(matched_keys),
            "unmatched_trials": unmatched,
            "mean_spend_delta_usd": (round(sum(paired_spend_delta)
                                           / len(paired_spend_delta), 6)
                                     if paired_spend_delta else None),
            "spend_delta_standard_error": _std_error(paired_spend_delta),
            "elapsed_p50_baseline_s": _percentile(
                paired_elapsed["baseline"], 50),
            "elapsed_p50_candidate_s": _percentile(
                paired_elapsed["candidate"], 50),
            "elapsed_p95_baseline_s": _percentile(
                paired_elapsed["baseline"], 95),
            "elapsed_p95_candidate_s": _percentile(
                paired_elapsed["candidate"], 95),
        },
        "strata": strata,
        "adoption_evidence": adoption_evidence,
        "viability": viability,
        "inconclusive_reasons": inconclusive_reasons,
        "rejection_reasons": errors,
        "cap_usd": cap_usd,
        "cap_exhausted": cap_exhausted,
        "calibration": {
            "revision": str(calibration.get("revision") or ""),
            "samples": int(calibration.get("samples") or 0),
            "stale": stale,
            "insufficient": insufficient,
        },
        "historical_execution": {
            "condition": CONDITION_ARCHIVED,
            "available": historical_available,
            "label": ("archived v0.9.2 defaults"
                      if historical_available else
                      "UNAVAILABLE HISTORICAL EXECUTION (no exact archived "
                      "v0.9.2 baseline identity)"),
            "trials": historical.get("trials", 0),
        },
        # WP-9306 Repair 1 (F01): ANY non-measured trial (simulated flag or
        # evidence label != measured) keeps this True -- a single measured
        # unrelated trial can never flip the report to "measured".
        "simulated_evidence": any(
            bool(t.get("simulated"))
            or str(t.get("evidence") or "") != EVIDENCE_MEASURED
            for t in trials) if trials else True,
    }
    report["adoption"] = evaluate_adoption(report)
    return report


# ---------------------------------------------------------------------------
# Adoption gate
# ---------------------------------------------------------------------------
ADOPTION_MIN_SAVINGS = Decimal("0.20")     # >=20% lower metered cost per root
ADOPTION_MAX_P95_SLOWDOWN = Decimal("0.10")  # <=10% p95 slowdown


def evaluate_adoption(report: dict) -> dict:
    """The adoption gate. ONLY measured matched hosted-only results may
    establish adoption; simulated evidence always yields
    ``adoption_eligible=false``, even when synthetic values satisfy every
    threshold.

    WP-9306 Repair 1 (F01): the gate fails closed unless EVERY matched
    hosted-only baseline/candidate trial is measured (``simulated is
    False`` and ``evidence == "measured"``), per the frozen
    ``report["adoption_evidence"]`` facts. Reports without those facts fail
    closed as well."""
    per = report.get("conditions") or {}
    baseline = per.get(ADOPTION_BASELINE) or {}
    candidate = per.get(ADOPTION_CANDIDATE) or {}
    paired = report.get("paired") or {}
    simulated = bool(report.get("simulated_evidence", True))
    adopt_evidence = report.get("adoption_evidence") or {}
    matched_measured = (bool(adopt_evidence.get("all_matched_measured"))
                        and int(adopt_evidence.get("matched_trials") or 0)
                        > 0)
    checks: dict[str, dict] = {}

    def _record(name: str, ok: bool | None, detail: str):
        checks[name] = {"passed": ok, "detail": detail}

    if matched_measured:
        _record("measured_evidence", True,
                "every matched baseline/candidate trial is measured "
                "(simulated is False and evidence == 'measured')")
    else:
        _record("measured_evidence", False,
                "simulated/unmeasured evidence can never establish "
                "adoption: every matched baseline/candidate trial must be "
                "measured (simulated is False and evidence == 'measured')")
    if report.get("viability") not in ("viable", None):
        _record("viability", False,
                f"report viability is {report.get('viability')}")
    else:
        _record("viability", True, "report viable")
    if report.get("cap_exhausted"):
        _record("cap", False, "metered-spend cap exhausted")
    else:
        _record("cap", True, "cap not exhausted")

    base_spend = baseline.get("metered_spend_per_verified_root")
    cand_spend = candidate.get("metered_spend_per_verified_root")
    savings = None
    if base_spend not in (None, "") and cand_spend not in (None, ""):
        try:
            b, c = Decimal(str(base_spend)), Decimal(str(cand_spend))
            if b > 0:
                savings = (b - c) / b
        except Exception:
            savings = None
    if savings is None:
        _record("cost_per_verified_root", False,
                "metered spend per verified root not comparable")
    else:
        _record("cost_per_verified_root", savings >= ADOPTION_MIN_SAVINGS,
                f"savings={savings.quantize(Decimal('0.0001'))} "
                f"(threshold {ADOPTION_MIN_SAVINGS})")

    base_fp = int(baseline.get("first_pass_verified") or 0)
    cand_fp = int(candidate.get("first_pass_verified") or 0)
    base_v = int(baseline.get("verified_roots") or 0)
    cand_v = int(candidate.get("verified_roots") or 0)
    _record("first_pass_success", cand_fp >= base_fp,
            f"first-pass {cand_fp} vs baseline {base_fp}")
    _record("final_success", cand_v >= base_v,
            f"verified roots {cand_v} vs baseline {base_v}")
    _record("rescues", int(candidate.get("rescues") or 0)
            <= int(baseline.get("rescues") or 0),
            "no additional rescues")
    _record("safety", int(candidate.get("safety_regressions") or 0) == 0,
            "no safety regression")

    p95b = paired.get("elapsed_p95_baseline_s")
    p95c = paired.get("elapsed_p95_candidate_s")
    slowdown = None
    if p95b and p95c and float(p95b) > 0:
        # Exact Decimal arithmetic so the 10% edge is a true boundary.
        slowdown = (Decimal(str(float(p95c)))
                    / Decimal(str(float(p95b)))) - Decimal("1")
    if slowdown is None:
        _record("p95_slowdown", False, "p95 elapsed not comparable")
    else:
        _record("p95_slowdown", slowdown <= ADOPTION_MAX_P95_SLOWDOWN,
                f"p95 slowdown={slowdown.quantize(Decimal('0.0001'))} "
                f"(threshold {ADOPTION_MAX_P95_SLOWDOWN})")

    hosted_only = (CONDITION_BY_ID.get(ADOPTION_BASELINE, {}).get("hosted_only")
                   and CONDITION_BY_ID.get(ADOPTION_CANDIDATE, {}).get(
                       "hosted_only"))
    _record("hosted_only_matched", bool(hosted_only),
            "adoption comparators are hosted-only")

    # WP-9306 Repair 1 (F01): fail closed -- eligibility requires every
    # matched comparator trial to be measured, on top of viability, cap and
    # every recorded check.
    eligible = (matched_measured
                and report.get("viability") == "viable"
                and not report.get("cap_exhausted")
                and all(check.get("passed") for check in checks.values()))
    return {
        "adoption_eligible": bool(eligible),
        "simulated": simulated,
        "savings_fraction": (str(savings.quantize(Decimal("0.0001")))
                             if savings is not None else None),
        "p95_slowdown": (str(slowdown.quantize(Decimal("0.0001")))
                         if slowdown is not None else None),
        "checks": checks,
        "strata_reported_separately": bool(report.get("strata")),
    }


# ---------------------------------------------------------------------------
# Readable rendering
# ---------------------------------------------------------------------------
def render_report(report: dict) -> str:
    """The readable export of one ``wp9306.report.v1`` (full precision stays
    in the JSON export)."""
    lines = [f"WP-9306 economy benchmark report ({REPORT_SCHEMA})"]
    lines.append(f"viability: {report.get('viability')}")
    for reason in report.get("rejection_reasons") or []:
        lines.append(f"  REJECTED: {reason}")
    for reason in report.get("inconclusive_reasons") or []:
        lines.append(f"  inconclusive: {reason}")
    lines.append("")
    lines.append("Per condition:")
    for condition, row in (report.get("conditions") or {}).items():
        lines.append(f"  {condition}: trials={row.get('trials')} "
                     f"verified_roots={row.get('verified_roots')} "
                     f"spend={row.get('spend_usd')} "
                     f"per_verified_root="
                     f"{row.get('metered_spend_per_verified_root')}")
        lines.append(f"    first_pass={row.get('first_pass_verified')} "
                     f"rescues={row.get('rescues')} "
                     f"safety={row.get('safety_regressions')} "
                     f"p50={row.get('elapsed_p50_s')}s "
                     f"p95={row.get('elapsed_p95_s')}s "
                     f"requests={row.get('requests')} "
                     f"retries={row.get('retries')} "
                     f"route_changes={row.get('route_changes')}")
        tokens = row.get("tokens") or {}
        lines.append(f"    tokens prompt={tokens.get('prompt')} "
                     f"completion={tokens.get('completion')} "
                     f"reasoning={tokens.get('reasoning')} "
                     f"cache_read={tokens.get('cache_read')} "
                     f"cache_write={tokens.get('cache_write')} "
                     f"coverage={row.get('receipt_coverage')}")
    paired = report.get("paired") or {}
    lines.append("")
    lines.append(f"Paired ({paired.get('baseline')} vs "
                 f"{paired.get('candidate')}): matched="
                 f"{paired.get('matched_trials')} unmatched="
                 f"{paired.get('unmatched_trials')} "
                 f"mean_delta={paired.get('mean_spend_delta_usd')} "
                 f"se={paired.get('spend_delta_standard_error')}")
    hist = report.get("historical_execution") or {}
    lines.append(f"Historical execution: {hist.get('label')}")
    adoption = report.get("adoption") or {}
    lines.append(f"Adoption eligible: {adoption.get('adoption_eligible')} "
                 f"(simulated={adoption.get('simulated')})")
    for name, check in (adoption.get("checks") or {}).items():
        lines.append(f"  {name}: {'PASS' if check.get('passed') else 'FAIL'}"
                     f" -- {check.get('detail')}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Offline readiness entry point (used by `pdc bench economy`)
# ---------------------------------------------------------------------------
def economy_readiness(*, base_dir: Path | None = None,
                      candidate_sha: str = "",
                      baseline_identity: str = "",
                      seed: int = DEFAULT_SEED,
                      repetitions: int = DEFAULT_REPETITIONS,
                      cap_usd: str = "0",
                      grading_sample: dict | None = None) -> dict:
    """One fully offline readiness pass:

    1. freeze the representative fixture manifest + seeded schedule;
    2. exercise every arm with deterministic simulated receipts;
    3. verify real grading isolation on an executable sample fixture (when
       ``grading_sample`` provides root/task/grader_dir);
    4. label the archived condition's unavailable historical execution;
    5. return the manifest, schedule summary, report and exports.

    Nothing here contacts a provider; simulated arm labels can never establish
    historical results or enable adoption."""
    tasks = default_representative_tasks()
    manifest = build_manifest(
        candidate_sha=candidate_sha, baseline_identity=baseline_identity,
        tasks=tasks, repetitions=repetitions, seed=seed,
        cap_usd=cap_usd,
        calibration={"revision": "unpriced", "samples": 0})
    schedule = seeded_schedule(manifest)
    trials = [simulate_trial(manifest, entry) for entry in schedule]
    report = aggregate_report(manifest, trials)
    result = {
        "manifest": manifest,
        "schedule_entries": len(schedule),
        "trials": len(trials),
        "report": report,
        "grading_isolation": None,
        "exports": {},
    }
    if grading_sample:
        try:
            result["grading_isolation"] = verify_grading_isolation(
                Path(grading_sample["root"]), grading_sample["task"],
                grading_sample.get("grader_dir"))
        except Exception as exc:
            result["grading_isolation"] = {"error": str(exc)}
    if base_dir is not None:
        base = Path(base_dir)
        base.mkdir(parents=True, exist_ok=True)
        json_path = base / "wp9306_economy_report.json"
        txt_path = base / "wp9306_economy_report.txt"
        manifest_path = base / "wp9306_economy_manifest.json"
        json_path.write_text(json.dumps(
            {"manifest": manifest, "report": report},
            indent=2, default=str), encoding="utf-8")
        txt_path.write_text(render_report(report), encoding="utf-8")
        manifest_path.write_text(json.dumps(
            manifest, indent=2, default=str), encoding="utf-8")
        result["exports"] = {"json": str(json_path),
                             "readable": str(txt_path),
                             "manifest": str(manifest_path)}
    return result


# ===========================================================================
# WP-9804: Real-World vs. Advertised Cost Benchmark
# ===========================================================================
COST_BENCHMARK_SCHEMA = "wp9804.cost_benchmark.v1"
COST_FIXTURE_SCHEMA = "wp9804.cost_fixture.v1"
COST_BENCHMARK_LABEL = "Measured benchmark evidence (not a settled invoice)"
COST_WORKLOADS = (
    "short_bug_fix",
    "multi_turn_debug_long_logs",
    "multi_file_refactor",
    "review_dogfood_loop",
)
COST_FIXTURE_NAMES = (
    "all",
    "clean_control",
    "cache_read_dominance",
    "reasoning_inflation",
)
_COST_CENT = Decimal("0.01")
_COST_MICRO = Decimal("0.000001")
_COST_NANO = Decimal("0.000000001")
_COST_MILLION = Decimal("1000000")
_COST_ZERO = Decimal("0")
_COST_WORKLOAD_TITLES = {
    "short_bug_fix": "Short bug fix",
    "multi_turn_debug_long_logs": "Multi-turn debug with long logs",
    "multi_file_refactor": "Multi-file refactor",
    "review_dogfood_loop": "Review / dogfood loop",
}
_COST_WORKLOAD_SPECS = (
    ("short_bug_fix", ((10000, 800), (15000, 1200))),
    ("multi_turn_debug_long_logs",
     ((50000, 1500), (40000, 1800), (30000, 2200))),
    ("multi_file_refactor", ((25000, 2000), (30000, 2500), (20000, 2000))),
    ("review_dogfood_loop", ((18000, 1500), (22000, 1800))),
)
_COST_RATE_KEYS = (
    "input_per_mtok",
    "output_per_mtok",
    "cache_read_per_mtok",
    "cache_write_per_mtok",
    "reasoning_per_mtok",
)
_COST_USAGE_DISCREPANCY_TOLERANCE = Decimal("0.15")


def _cost_decimal(value, default=None):
    if value is None or isinstance(value, bool):
        return default
    try:
        d = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return default
    return d if d.is_finite() else default


def _cost_money_text(value):
    if value is None:
        return None
    d = value if isinstance(value, Decimal) else _cost_decimal(value, _COST_ZERO)
    if d == 0:
        return "0"
    text = format(d, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def _cost_round_nano(value):
    if value is None:
        return _COST_ZERO
    if value <= 0:
        return _COST_ZERO
    return value.quantize(_COST_NANO, rounding=ROUND_HALF_UP)


def _cost_settlement_micro_usd(value):
    """Exact Decimal settlement granularity: nano round then micro half-up."""
    if value is None:
        return 0
    rounded_nano = _cost_round_nano(value if isinstance(value, Decimal)
                                    else _cost_decimal(value, _COST_ZERO))
    if rounded_nano <= 0:
        return 0
    micro = (rounded_nano / _COST_MICRO).quantize(
        Decimal("1"), rounding=ROUND_HALF_UP)
    return int(micro)


def _cost_settlement_amount(value):
    """Return ``(settlement_usd, settlement_micro_usd)`` as exact Decimal."""
    micro = _cost_settlement_micro_usd(value)
    return Decimal(micro) * _COST_MICRO, micro


def _cost_int(value, *, field, default=0):
    if value is None:
        return default
    if isinstance(value, bool):
        raise ValueError(f"{field} must be a non-negative integer")
    if isinstance(value, int):
        n = value
    elif isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            raise ValueError(f"{field} must be a non-negative integer")
        n = int(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return default
        try:
            n = int(text)
        except ValueError as exc:
            raise ValueError(f"{field} must be a non-negative integer") from exc
    else:
        raise ValueError(f"{field} must be a non-negative integer")
    if n < 0:
        raise ValueError(f"{field} must be non-negative")
    return n


def _cost_rate_key(key):
    text = str(key or "").strip().lower()
    aliases = {
        "input": "input_per_mtok",
        "input_per_mtok": "input_per_mtok",
        "price_input_per_mtok": "input_per_mtok",
        "output": "output_per_mtok",
        "output_per_mtok": "output_per_mtok",
        "price_output_per_mtok": "output_per_mtok",
        "cache_read": "cache_read_per_mtok",
        "cache_read_per_mtok": "cache_read_per_mtok",
        "cached_per_mtok": "cache_read_per_mtok",
        "price_cached_per_mtok": "cache_read_per_mtok",
        "cache_write": "cache_write_per_mtok",
        "cache_write_per_mtok": "cache_write_per_mtok",
        "price_cache_write_per_mtok": "cache_write_per_mtok",
        "reasoning": "reasoning_per_mtok",
        "reasoning_per_mtok": "reasoning_per_mtok",
        "price_reasoning_per_mtok": "reasoning_per_mtok",
    }
    return aliases.get(text, "")


def _parse_cost_rates(raw, *, require_io=False, base=None):
    """Parse one rates mapping into exact Decimal rates (no float drift)."""
    out = dict(base or {})
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ValueError("rates must be an object")
    for key, value in raw.items():
        canonical = _cost_rate_key(key)
        if not canonical:
            continue
        if value is None or str(value).strip() == "":
            if canonical == "reasoning_per_mtok":
                out[canonical] = None
            continue
        d = _cost_decimal(value)
        if d is None or d < 0:
            raise ValueError(f"rate {canonical} must be a non-negative number")
        out[canonical] = d
    if require_io:
        if out.get("input_per_mtok") is None or out.get("output_per_mtok") is None:
            raise ValueError("rates require input_per_mtok and output_per_mtok")
    return out


def _build_cost_fixture(name):
    name = str(name or "").strip()
    if name == "cache_read_dominance":
        mode = "cache"
        model = "mistral-large-latest"
        profile = "mistral-aar-v096"
        rates = {
            "input_per_mtok": "2.00",
            "output_per_mtok": "6.00",
            "cache_read_per_mtok": "0.20",
            "cache_write_per_mtok": "2.00",
        }
        description = (
            "Replays the v0.9.6 AAR Mistral 82% cache-read spike: 82% of "
            "prompt tokens are cache reads across four workloads.")
    elif name == "reasoning_inflation":
        mode = "reason"
        model = "reasoning-output-model"
        profile = "reasoning-folded"
        rates = {
            "input_per_mtok": "2.00",
            "output_per_mtok": "8.00",
            "cache_read_per_mtok": "0.20",
            "cache_write_per_mtok": "2.00",
        }
        description = (
            "Un-metered reasoning folded into billed completion output: 75% "
            "of completion tokens are hidden reasoning.")
    elif name == "all":
        mode = "clean"
        model = "benchmark-control-1"
        profile = "benchmark-control"
        rates = {
            "input_per_mtok": "2.00",
            "output_per_mtok": "6.00",
            "cache_read_per_mtok": "0.20",
            "cache_write_per_mtok": "2.00",
        }
        description = (
            "Default four-workload benchmark suite across short bug fix, "
            "multi-turn debug with long logs, multi-file refactor, and "
            "review/dogfood loop.")
    else:
        name = "clean_control"
        mode = "clean"
        model = "benchmark-control-1"
        profile = "benchmark-control"
        rates = {
            "input_per_mtok": "2.00",
            "output_per_mtok": "6.00",
            "cache_read_per_mtok": "0.20",
            "cache_write_per_mtok": "2.00",
        }
        description = (
            "Clean control: no cache reads/writes, no folded reasoning, no "
            "retries and no usage discrepancy; multiplier expected at 1.0.")
    tasks = []
    for workload, turns_spec in _COST_WORKLOAD_SPECS:
        turns = []
        for idx, (prompt, base_out) in enumerate(turns_spec, 1):
            if mode == "cache":
                fresh = (prompt * 18) // 100
                cache_read = prompt - fresh
                cache_write = 0
                reasoning = 0
                visible = base_out
                completion = base_out
            elif mode == "reason":
                fresh = prompt
                cache_read = 0
                cache_write = 0
                visible = base_out
                reasoning = base_out * 3
                completion = visible + reasoning
            else:
                fresh = prompt
                cache_read = 0
                cache_write = 0
                reasoning = 0
                visible = base_out
                completion = base_out
            effective_prompt = fresh + cache_read + cache_write
            turns.append({
                "turn": idx,
                "prompt_tokens": effective_prompt,
                "completion_tokens": completion,
                "cache_read": cache_read,
                "cache_write": cache_write,
                "reasoning": reasoning,
                "visible_output": visible,
                "fresh_input": fresh,
                "requests": 1,
                "estimated_tokens": effective_prompt + completion,
            })
        tasks.append({
            "task_id": workload,
            "workload": workload,
            "title": _COST_WORKLOAD_TITLES.get(workload, workload),
            "verified": True,
            "retries": 0,
            "repairs": 0,
            "attempts": [{
                "attempt_id": f"{workload}-att-01",
                "turns": turns,
            }],
        })
    return {
        "schema": COST_FIXTURE_SCHEMA,
        "fixture": name,
        "label": _COST_WORKLOAD_TITLES.get(name, name),
        "description": description,
        "profile": profile,
        "model": model,
        "simulated": True,
        "rates": rates,
        "tasks": tasks,
    }


def _cost_fixture_descriptor(name):
    data = _build_cost_fixture(name)
    return {
        "id": name,
        "name": name,
        "label": name.replace("_", " "),
        "description": data["description"],
        "workloads": list(COST_WORKLOADS),
        "simulated": True,
        "schema": COST_FIXTURE_SCHEMA,
    }


COST_FIXTURES = {
    name: _cost_fixture_descriptor(name) for name in COST_FIXTURE_NAMES
}


def list_cost_fixtures():
    """Descriptors for the built-in deterministic cost fixtures."""
    return [dict(COST_FIXTURES[name]) for name in COST_FIXTURE_NAMES]


def validate_cost_fixture(data):
    """Return structural validation errors (empty list = valid)."""
    errors = []
    if not isinstance(data, dict):
        return ["fixture must be a JSON object"]
    if str(data.get("schema") or "") != COST_FIXTURE_SCHEMA:
        errors.append(f"fixture schema must be {COST_FIXTURE_SCHEMA}")
    tasks = data.get("tasks")
    if not isinstance(tasks, list) or not tasks:
        errors.append("fixture needs a non-empty tasks list")
    if data.get("rates") is not None:
        try:
            _parse_cost_rates(data.get("rates"), require_io=False)
        except ValueError as exc:
            errors.append(f"rates: {exc}")
    return errors


def _load_cost_fixture_source(source, cfg=None, profile=""):
    text = str(source or "").strip()
    path_like = text.lower().endswith(".json")
    path = Path(text).expanduser()
    if path_like or (text and path.exists()):
        if not path.is_file():
            raise ValueError(f"fixture file not found: {text}")
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise ValueError(f"fixture is not valid JSON: {text}") from exc
        errors = validate_cost_fixture(raw)
        if errors:
            raise ValueError("invalid cost fixture: " + "; ".join(errors))
        return raw, (str(raw.get("fixture") or path.name))
    if text in COST_FIXTURE_NAMES:
        raw = _build_cost_fixture(text)
        return raw, text
    raise ValueError(
        f"Unknown cost fixture {text!r}. Valid fixtures: "
        f"{', '.join(COST_FIXTURE_NAMES)}, or a path to a JSON fixture.")


def normalize_cost_fixtures(fixture):
    """Normalize fixture name(s)/path(s) to an ordered distinct list."""
    if fixture is None:
        return ["all"]
    if isinstance(fixture, str):
        raw_items = [fixture]
    elif isinstance(fixture, (list, tuple)):
        raw_items = list(fixture)
    else:
        raw_items = [str(fixture)]
    out = []
    for item in raw_items:
        if isinstance(item, (list, tuple)):
            parts = []
            for sub in item:
                parts.extend(str(sub or "").split(","))
        else:
            parts = str(item or "").split(",")
        for part in parts:
            key = part.strip()
            if key and key not in out:
                out.append(key)
    return out or ["all"]


def _profile_endpoint_info(profile, cfg):
    try:
        from . import bench_intelligence
        return bench_intelligence._profile_endpoint_info(profile, cfg)
    except Exception:
        return {
            "profile": str(profile or ""),
            "base_url": str(getattr(cfg, "base_url", "") or ""),
            "provider": str(getattr(cfg, "provider", "") or ""),
            "model": str(getattr(cfg, "model", "") or ""),
            "tier": str(getattr(cfg, "active_tier", "")
                        or getattr(cfg, "tier", "") or ""),
            "loopback": True,
        }


def profile_is_hosted(profile="", cfg=None):
    try:
        from . import bench_intelligence
        return bool(bench_intelligence.profile_is_hosted(profile, cfg))
    except Exception:
        return False


def _parse_cost_cap(value):
    if value is None:
        return None, None
    if isinstance(value, bool):
        return None, "max_cost must be a finite number > 0 USD"
    if isinstance(value, Decimal):
        d = value
    else:
        d = _cost_decimal(value)
    if d is None or not d.is_finite() or d <= 0:
        return None, "max_cost must be a finite number > 0 USD"
    return d, None


def cost_guard_info(cfg=None, profile=""):
    raw_profile = str(profile or "").strip()
    explicit_profile = raw_profile not in ("", "default")
    hosted = bool(explicit_profile and profile_is_hosted(raw_profile, cfg))
    return {
        "hosted_requires_consent": True,
        "requires_consent": True,
        "requires_finite_max_cost": True,
        "requires_cap": True,
        "local_offline": True,
        "loopback_allowed": True,
        "offline_replay_allowed": True,
        "allowed": not hosted,
        "default_max_cost": 1.0,
        "default_max_cost_usd": 1.0,
        "rule": (
            "Recorded/loopback fixtures replay offline by default with 0 "
            "sends. An explicitly selected non-loopback hosted profile "
            "requires allow_hosted=True AND a finite max_cost > 0; "
            "otherwise refused before dispatch with 0 sends."),
        "profile": raw_profile or "default",
        "hosted": hosted,
    }


def _resolve_cost_fixture_rates(raw, cfg, profile):
    raw_rates = None
    if isinstance(raw, dict):
        raw_rates = raw.get("rates")
        if not raw_rates:
            raw_rates = raw.get("advertised_list_rates")
    if isinstance(raw_rates, dict) and raw_rates:
        rates = _parse_cost_rates(raw_rates, require_io=True)
        meta = {
            "source": "fixture",
            "rate_source": "fixture",
            "billing_mode": "metered_api",
            "verified": True,
            "effective_date": "",
        }
        return rates, meta
    if cfg is not None:
        try:
            from . import billing
            info = billing.resolve_profile_rate_summary(cfg, profile)
        except Exception:
            info = {}
        if (isinstance(info, dict) and not info.get("unknown")
                and info.get("input_per_mtok") is not None
                and info.get("output_per_mtok") is not None):
            rates = _parse_cost_rates({
                "input_per_mtok": info.get("input_per_mtok"),
                "output_per_mtok": info.get("output_per_mtok"),
                "cache_read_per_mtok": info.get("cached_per_mtok"),
                "cache_write_per_mtok": info.get("cache_write_per_mtok"),
                "reasoning_per_mtok": info.get("reasoning_per_mtok"),
            }, require_io=True)
            return rates, {
                "source": str(info.get("rate_source") or "profile"),
                "rate_source": str(info.get("rate_source") or "profile"),
                "billing_mode": str(info.get("billing_mode") or ""),
                "verified": bool(info.get("verified")),
                "effective_date": str(info.get("effective_date") or ""),
            }
    return {}, {
        "source": "fixture",
        "rate_source": "fixture",
        "billing_mode": "metered_api",
        "verified": True,
        "effective_date": "",
    }


def _advertised_rates_payload(rates, meta):
    def _as_num(key):
        val = rates.get(key)
        if val is None:
            return None
        return float(val)

    payload = {
        "input_per_mtok": _as_num("input_per_mtok"),
        "output_per_mtok": _as_num("output_per_mtok"),
        "cache_read_per_mtok": _as_num("cache_read_per_mtok"),
        "cached_per_mtok": _as_num("cache_read_per_mtok"),
        "cache_write_per_mtok": _as_num("cache_write_per_mtok"),
        "reasoning_per_mtok": _as_num("reasoning_per_mtok"),
        "currency": "USD",
        "source": meta.get("source", "fixture"),
        "rate_source": meta.get("rate_source", "fixture"),
        "billing_mode": meta.get("billing_mode", "metered_api"),
        "verified": bool(meta.get("verified", True)),
        "unknown": False,
        "effective_date": meta.get("effective_date", ""),
    }
    for key in _COST_RATE_KEYS:
        val = rates.get(key)
        payload[key + "_exact"] = None if val is None else _cost_money_text(val)
    return payload


def _normalize_cost_fixture(raw, base_rates, model, fixture_name,
                            simulated=True):
    tasks_raw = raw.get("tasks") if isinstance(raw, dict) else None
    if not isinstance(tasks_raw, list) or not tasks_raw:
        raise ValueError("cost fixture needs a non-empty tasks list")
    normalized = []
    for task_idx, task in enumerate(tasks_raw, 1):
        if not isinstance(task, dict):
            raise ValueError("each task must be an object")
        task_id = str(task.get("task_id") or task.get("id")
                      or f"task-{task_idx}")
        workload = str(task.get("workload") or task.get("work_type")
                       or task_id)
        verified = bool(task.get("verified", True))
        task_rates = dict(base_rates)
        if task.get("rates"):
            task_rates = _parse_cost_rates(task.get("rates"), base=task_rates)
        attempts_raw = task.get("attempts")
        if not isinstance(attempts_raw, list) or not attempts_raw:
            if isinstance(task.get("turns"), list):
                attempts_raw = [{
                    "attempt_id": f"{task_id}-att-01",
                    "turns": task.get("turns"),
                }]
            else:
                attempts_raw = [{
                    "attempt_id": f"{task_id}-att-01",
                    "turns": [task],
                }]
        task_retries = _cost_int(task.get("retries"), field="retries",
                                 default=0)
        task_repairs = _cost_int(task.get("repairs"), field="repairs",
                                 default=0)
        task_est = task.get("estimated_tokens")
        if task_est is None:
            task_est = task.get("estimated_total_tokens")
        any_explicit_flag = False
        for attempt in attempts_raw:
            if isinstance(attempt, dict) and any(
                    key in attempt for key in ("retry", "is_retry",
                                               "retry_of", "repair",
                                               "is_repair")):
                any_explicit_flag = True
        turns_out = []
        for att_idx, attempt in enumerate(attempts_raw, 1):
            if not isinstance(attempt, dict):
                raise ValueError("each attempt must be an object")
            attempt_id = str(attempt.get("attempt_id")
                             or f"{task_id}-att-{att_idx:02d}")
            attempt_rates = dict(task_rates)
            if attempt.get("rates"):
                attempt_rates = _parse_cost_rates(
                    attempt.get("rates"), base=attempt_rates)
            retry_flag = bool(attempt.get("retry") or attempt.get("is_retry")
                              or attempt.get("retry_of"))
            repair_flag = bool(attempt.get("repair")
                               or attempt.get("is_repair"))
            if not any_explicit_flag and (task_retries or task_repairs):
                # Task-level retry/repair counts mark the trailing attempts
                # as overhead when no attempt-level flags were recorded.
                from_end = len(attempts_raw) - att_idx
                if att_idx > 1 and from_end < (task_retries + task_repairs):
                    if from_end < task_repairs:
                        repair_flag = True
                    else:
                        retry_flag = True
                elif len(attempts_raw) == 1 and task_retries > 0:
                    retry_flag = True
                elif len(attempts_raw) == 1 and task_repairs > 0:
                    repair_flag = True
            attempt_est = attempt.get("estimated_tokens", task_est)
            if attempt_est is None:
                attempt_est = attempt.get("estimated_total_tokens")
            turns_raw = attempt.get("turns")
            if not isinstance(turns_raw, list) or not turns_raw:
                turns_raw = [attempt]
            for turn_idx, turn in enumerate(turns_raw, 1):
                if not isinstance(turn, dict):
                    raise ValueError("each turn must be an object")
                usage = turn.get("usage")
                usage = usage if isinstance(usage, dict) else {}
                rates = dict(attempt_rates)
                if turn.get("rates"):
                    rates = _parse_cost_rates(turn.get("rates"), base=rates)

                def _pick(*keys):
                    for key in keys:
                        if key in turn and turn.get(key) is not None:
                            return turn.get(key)
                    for key in keys:
                        if key in usage and usage.get(key) is not None:
                            return usage.get(key)
                    return None

                raw_prompt = _pick("prompt_tokens", "input_tokens", "prompt")
                raw_completion = _pick("completion_tokens", "output_tokens",
                                       "completion")
                raw_cache_read = _pick("cache_read", "cache_read_tokens",
                                       "cached_tokens", "cached_input_tokens")
                raw_cache_write = _pick("cache_write", "cache_write_tokens",
                                        "cache_creation_input_tokens")
                raw_reasoning = _pick("reasoning", "reasoning_tokens")
                raw_visible = _pick("visible_output", "visible_output_tokens")
                raw_fresh = _pick("fresh_input", "fresh_input_tokens")
                cache_read = _cost_int(raw_cache_read, field="cache_read",
                                       default=0)
                cache_write = _cost_int(raw_cache_write, field="cache_write",
                                        default=0)
                reasoning = _cost_int(raw_reasoning, field="reasoning",
                                      default=0)
                if raw_prompt is None:
                    fresh_probe = (_cost_int(raw_fresh, field="fresh_input",
                                             default=0)
                                   if raw_fresh is not None else 0)
                    prompt = fresh_probe + cache_read + cache_write
                else:
                    prompt = _cost_int(raw_prompt, field="prompt_tokens",
                                       default=0)
                if prompt <= 0 and cache_read + cache_write > 0:
                    prompt = cache_read + cache_write
                if raw_fresh is not None:
                    fresh = _cost_int(raw_fresh, field="fresh_input",
                                      default=0)
                else:
                    fresh = max(0, prompt - cache_read - cache_write)
                prompt_effective = fresh + cache_read + cache_write
                visible = (_cost_int(raw_visible,
                                     field="visible_output", default=0)
                           if raw_visible is not None else None)
                if raw_completion is None:
                    completion = (visible or 0) + reasoning
                else:
                    completion = _cost_int(raw_completion,
                                           field="completion_tokens",
                                           default=0)
                if visible is None:
                    visible = max(0, completion - reasoning)
                if completion < visible + reasoning:
                    completion = visible + reasoning
                if reasoning > completion:
                    completion = reasoning
                requests = _cost_int(turn.get("requests",
                                              turn.get("request_count", 1)),
                                     field="requests", default=1)
                est_val = turn.get("estimated_tokens", attempt_est)
                if est_val is None:
                    est_val = turn.get("estimated_total_tokens")
                est_tokens = None
                if est_val is not None:
                    est_tokens = _cost_int(est_val, field="estimated_tokens",
                                           default=0)
                total_val = _pick("provider_total_tokens", "total_tokens")
                if total_val is None:
                    total_val = (attempt.get("provider_total_tokens")
                                 or task.get("provider_total_tokens"))
                provider_total = None
                if total_val is not None:
                    provider_total = _cost_int(
                        total_val, field="provider_total_tokens", default=0)
                billed_total = _pick("billed_total_usd", "billed_total",
                                     "billed_usd")
                if billed_total is None:
                    billed_total = (attempt.get("billed_total_usd")
                                    or task.get("billed_total_usd"))
                billed_dec = _cost_decimal(billed_total)
                ctx_threshold = turn.get("context_threshold_tokens")
                if ctx_threshold is None:
                    ctx_threshold = task.get("context_threshold_tokens")
                if ctx_threshold is not None:
                    ctx_threshold = _cost_int(
                        ctx_threshold, field="context_threshold_tokens",
                        default=0)
                long_context = bool(
                    turn.get("long_context")
                    or str(turn.get("context_tier") or "").lower()
                    == "long_context"
                    or str(task.get("context_tier") or "").lower()
                    == "long_context")
                if (rates.get("input_per_mtok") is None
                        or rates.get("output_per_mtok") is None):
                    raise ValueError(
                        f"task {task_id!r} turn {turn_idx} has no complete "
                        "rates (input_per_mtok/output_per_mtok required)")
                turns_out.append({
                    "task_id": task_id,
                    "workload": workload,
                    "fixture": fixture_name,
                    "model": str(task.get("model") or model),
                    "attempt_id": attempt_id,
                    "attempt_index": att_idx,
                    "turn_index": turn_idx,
                    "verified": verified,
                    "prompt_tokens": prompt_effective,
                    "fresh_input": fresh,
                    "cache_read": cache_read,
                    "cache_write": cache_write,
                    "completion_tokens": completion,
                    "visible_output": visible,
                    "reasoning": reasoning,
                    "requests": requests,
                    "estimated_tokens": est_tokens,
                    "provider_total_tokens": provider_total,
                    "billed_total_usd": billed_dec,
                    "retry": bool(retry_flag),
                    "repair": bool(repair_flag),
                    "context_threshold_tokens": ctx_threshold,
                    "long_context": long_context,
                    "rates": rates,
                    "simulated": bool(simulated),
                })
        if not turns_out:
            raise ValueError(f"task {task_id!r} has no turns")
        normalized.append({
            "task_id": task_id,
            "workload": workload,
            "title": str(task.get("title")
                         or _COST_WORKLOAD_TITLES.get(workload, workload)),
            "fixture": fixture_name,
            "verified": verified,
            "turns": turns_out,
        })
    return normalized


def _cost_turn_pricing(turn):
    rates = turn["rates"]
    p_in = rates.get("input_per_mtok") or _COST_ZERO
    p_out = rates.get("output_per_mtok") or _COST_ZERO
    p_cached = rates.get("cache_read_per_mtok")
    if p_cached is None:
        p_cached = p_in
    p_write = rates.get("cache_write_per_mtok")
    if p_write is None:
        p_write = p_in
    p_reason = rates.get("reasoning_per_mtok")
    fresh = Decimal(int(turn["fresh_input"]))
    cached = Decimal(int(turn["cache_read"]))
    written = Decimal(int(turn["cache_write"]))
    completion = Decimal(int(turn["completion_tokens"]))
    visible = Decimal(int(turn["visible_output"]))
    reasoning = Decimal(int(turn["reasoning"]))
    input_cost = _cost_round_nano(fresh * p_in / _COST_MILLION)
    cache_read_cost = _cost_round_nano(cached * p_cached / _COST_MILLION)
    cache_write_cost = _cost_round_nano(written * p_write / _COST_MILLION)
    output_cost = _cost_round_nano(completion * p_out / _COST_MILLION)
    reason_rate = p_reason if p_reason is not None else p_out
    reasoning_cost = _cost_round_nano(
        reasoning * reason_rate / _COST_MILLION)
    total = _cost_round_nano(
        fresh * p_in / _COST_MILLION
        + cached * p_cached / _COST_MILLION
        + written * p_write / _COST_MILLION
        + completion * p_out / _COST_MILLION)
    prompt_total = fresh + cached + written
    naive = _cost_round_nano(
        prompt_total * p_in / _COST_MILLION
        + visible * p_out / _COST_MILLION)
    return {
        "input_cost_usd": input_cost,
        "cache_read_cost_usd": cache_read_cost,
        "cache_write_cost_usd": cache_write_cost,
        "output_cost_usd": output_cost,
        "reasoning_cost_usd": reasoning_cost,
        "total_usd": total,
        "naive_usd": naive,
    }


def _cost_quote_cfg(model, rates):
    from types import SimpleNamespace
    sources = {}
    attrs = {
        "base_url": "http://127.0.0.1:9/v1",
        "model": str(model or "wp9804-fixture-model"),
        "provider": "openai",
        "billing_mode": "metered_api",
        "tier": "",
        "active_tier": "",
        "active_profile": "",
        "profiles": {},
        "sources": sources,
    }
    attr_map = {
        "input_per_mtok": "price_input_per_mtok",
        "output_per_mtok": "price_output_per_mtok",
        "cache_read_per_mtok": "price_cached_per_mtok",
        "cache_write_per_mtok": "price_cache_write_per_mtok",
        "reasoning_per_mtok": "price_reasoning_per_mtok",
    }
    for key, attr in attr_map.items():
        val = rates.get(key)
        if val is None:
            continue
        attrs[attr] = float(val)
        sources[attr] = "config"
    return SimpleNamespace(**attrs)


def _cost_long_context_threshold(model, turn):
    explicit = turn.get("context_threshold_tokens")
    if explicit and int(explicit) > 0:
        return int(explicit)
    low = str(model or "").lower()
    try:
        from . import billing
        for needle, thr, _im, _om in billing._LONG_CONTEXT_TIERS:
            if needle in low:
                return int(thr)
    except Exception:
        pass
    return 200000


def _detect_cost_drivers(turns, *, total_cost, total_naive,
                         total_reasoning_cost):
    drivers = []
    total_fresh = sum(int(t["fresh_input"]) for t in turns)
    total_cr = sum(int(t["cache_read"]) for t in turns)
    total_cw = sum(int(t["cache_write"]) for t in turns)
    total_visible = sum(int(t["visible_output"]) for t in turns)
    total_reasoning = sum(int(t["reasoning"]) for t in turns)
    total_completion = sum(int(t["completion_tokens"]) for t in turns)
    total_requests = sum(int(t["requests"]) for t in turns)
    input_total = total_fresh + total_cr + total_cw
    all_tokens = input_total + total_completion
    cache_read_cost = sum(t["pricing"]["cache_read_cost_usd"] for t in turns)
    cache_cost_share = (float(cache_read_cost / total_cost)
                        if total_cost > 0 else 0.0)
    input_share = (float(Decimal(total_cr) / Decimal(input_total))
                   if input_total > 0 else 0.0)
    total_share = (float(Decimal(total_cr) / Decimal(all_tokens))
                   if all_tokens > 0 else 0.0)
    if (total_cr > 0 and
            (input_share >= 0.70 or total_share >= 0.70
             or cache_cost_share >= 0.50)):
        severity = ("high"
                    if (input_share >= 0.80 or cache_cost_share >= 0.60)
                    else "medium")
        drivers.append({
            "id": "cache_read_dominance",
            "severity": severity,
            "title": "Cache-read dominance",
            "detail": (
                f"Cache-read tokens are {input_share * 100:.1f}% of input "
                f"tokens ({total_cr:,} of {input_total:,}) and "
                f"{total_share * 100:.1f}% of all tokens; cache-read cost "
                f"share is {cache_cost_share * 100:.1f}%."),
            "evidence": {
                "cache_read_input_share": round(input_share, 6),
                "cache_read_total_share": round(total_share, 6),
                "cache_read_cost_share": round(cache_cost_share, 6),
                "cache_read_tokens": total_cr,
                "input_tokens": input_total,
            },
        })
    reasoning_share = (float(Decimal(total_reasoning)
                             / Decimal(total_completion))
                       if total_completion > 0 else 0.0)
    reasoning_cost_share = (float(total_reasoning_cost / total_cost)
                            if total_cost > 0 else 0.0)
    if (total_reasoning > 0 and
            (reasoning_share >= 0.20 or reasoning_cost_share >= 0.30)):
        severity = ("high"
                    if (reasoning_share >= 0.50
                        or reasoning_cost_share >= 0.50) else "medium")
        drivers.append({
            "id": "reasoning_inflation",
            "severity": severity,
            "title": "Reasoning inflation (folded into output)",
            "detail": (
                f"Reasoning tokens are folded into billed output: "
                f"{reasoning_share * 100:.1f}% of completion tokens "
                f"({total_reasoning:,} of {total_completion:,}) while "
                f"visible output is {total_visible:,} tokens; reasoning "
                f"cost share is {reasoning_cost_share * 100:.1f}%."),
            "evidence": {
                "reasoning_share_of_completion": round(reasoning_share, 6),
                "reasoning_cost_share": round(reasoning_cost_share, 6),
                "reasoning_tokens": total_reasoning,
                "visible_output_tokens": total_visible,
                "completion_tokens": total_completion,
            },
        })

    # Uncached rebuilds: repeated fresh context across turns without cache.
    by_task = {}
    for turn in turns:
        key = (turn.get("fixture") or "", turn["task_id"])
        by_task.setdefault(key, []).append(turn)
    rebuild_candidates = []
    for key, task_turns in by_task.items():
        if len(task_turns) < 2:
            continue
        cr = sum(int(t["cache_read"]) for t in task_turns)
        if cr > 0:
            continue
        fresh_values = [int(t["fresh_input"]) for t in task_turns]
        fresh_total = sum(fresh_values)
        max_fresh = max(fresh_values) if fresh_values else 0
        ratio = (float(Decimal(fresh_total) / Decimal(max_fresh))
                 if max_fresh > 0 else 0.0)
        repeated = max(fresh_values.count(v) for v in set(fresh_values)) >= 2
        if (len(task_turns) >= 3 and fresh_total >= 10000 and ratio >= 2.75) \
                or (repeated and max_fresh >= 1000):
            rebuild_candidates.append({
                "task_id": key[1],
                "turns": len(task_turns),
                "fresh_input_tokens": fresh_total,
                "max_turn_fresh_input_tokens": max_fresh,
                "rebuild_ratio": round(ratio, 4),
                "repeated_identical_fresh_input": bool(repeated),
            })
    if rebuild_candidates:
        worst = max(rebuild_candidates,
                    key=lambda c: (c["rebuild_ratio"],
                                   c["fresh_input_tokens"]))
        severity = ("high"
                    if worst["rebuild_ratio"] >= 3.5
                    or worst["fresh_input_tokens"] >= 200000
                    else "medium")
        drivers.append({
            "id": "uncached_rebuilds",
            "severity": severity,
            "title": "Uncached context rebuilds",
            "detail": (
                f"Fresh input is repeatedly rebuilt across turns without "
                f"cache reuse: {worst['fresh_input_tokens']:,} fresh input "
                f"tokens over {worst['turns']} turns "
                f"(rebuild ratio {worst['rebuild_ratio']:.2f}x, workload "
                f"{worst['task_id']})."),
            "evidence": {
                "workloads": rebuild_candidates,
                "worst_workload": worst["task_id"],
                "rebuild_ratio": worst["rebuild_ratio"],
                "fresh_input_tokens": worst["fresh_input_tokens"],
            },
        })

    # Tool turn churn: excessive turns / requests per task or overall.
    task_requests = {}
    task_turns_count = {}
    for turn in turns:
        key = (turn.get("fixture") or "", turn["task_id"])
        task_requests[key] = task_requests.get(key, 0) + int(
            turn["requests"])
        task_turns_count[key] = task_turns_count.get(key, 0) + 1
    max_task_requests = max(task_requests.values()) if task_requests else 0
    max_task_turns = (max(task_turns_count.values())
                      if task_turns_count else 0)
    fixture_requests = {}
    fixture_turns = {}
    for turn in turns:
        fx_key = str(turn.get("fixture") or "")
        fixture_requests[fx_key] = (fixture_requests.get(fx_key, 0)
                                    + int(turn["requests"]))
        fixture_turns[fx_key] = fixture_turns.get(fx_key, 0) + 1
    max_fixture_requests = (max(fixture_requests.values())
                            if fixture_requests else 0)
    max_fixture_turns = max(fixture_turns.values()) if fixture_turns else 0
    total_turns = len(turns)
    if (max_fixture_requests >= 16 or max_fixture_turns >= 12
            or max_task_requests >= 8 or max_task_turns >= 8):
        severity = ("high" if max_fixture_requests >= 40
                    or max_fixture_turns >= 30
                    or max_task_requests >= 20
                    or max_task_turns >= 20 else "medium")
        drivers.append({
            "id": "tool_turn_churn",
            "severity": severity,
            "title": "Tool-turn churn",
            "detail": (
                f"Excessive turn/request count: {total_turns} turns and "
                f"{total_requests} requests across workloads (max "
                f"{max_fixture_turns} turns / {max_fixture_requests} "
                f"requests per fixture; max {max_task_turns} turns / "
                f"{max_task_requests} requests in one task)."),
            "evidence": {
                "total_turns": total_turns,
                "total_requests": total_requests,
                "max_fixture_requests": max_fixture_requests,
                "max_fixture_turns": max_fixture_turns,
                "max_task_requests": max_task_requests,
                "max_task_turns": max_task_turns,
            },
        })

    # Long-context cliff: prompt exceeds the model/tier threshold or tier flag.
    cliff_turns = []
    for turn in turns:
        threshold = _cost_long_context_threshold(turn.get("model"), turn)
        prompt = int(turn["prompt_tokens"])
        if turn.get("long_context") or prompt > threshold:
            cliff_turns.append({
                "task_id": turn["task_id"],
                "workload": turn["workload"],
                "prompt_tokens": prompt,
                "threshold_tokens": threshold,
                "long_context_tier": bool(turn.get("long_context")),
            })
    if cliff_turns:
        worst_cliff = max(cliff_turns, key=lambda c: c["prompt_tokens"])
        severity = ("high"
                    if worst_cliff["prompt_tokens"]
                    > worst_cliff["threshold_tokens"] else "medium")
        drivers.append({
            "id": "long_context_cliff",
            "severity": severity,
            "title": "Long-context price cliff",
            "detail": (
                f"Prompt reached {worst_cliff['prompt_tokens']:,} tokens, "
                f"crossing the long-context tier threshold of "
                f"{worst_cliff['threshold_tokens']:,} tokens for workload "
                f"{worst_cliff['workload']}."),
            "evidence": {
                "max_prompt_tokens": worst_cliff["prompt_tokens"],
                "threshold_tokens": worst_cliff["threshold_tokens"],
                "workload": worst_cliff["workload"],
                "affected_turns": len(cliff_turns),
            },
        })

    # Usage discrepancy: provider-reported vs independent estimated tokens.
    est_turns = [t for t in turns
                 if t.get("estimated_tokens") is not None
                 and int(t["estimated_tokens"]) > 0]
    if est_turns:
        reported_total = 0
        estimated_total = 0
        worst_delta = Decimal("0")
        worst_turn = None
        for turn in est_turns:
            reported = turn.get("provider_total_tokens")
            if reported is None:
                reported = (int(turn["prompt_tokens"])
                            + int(turn["completion_tokens"]))
            estimated = int(turn["estimated_tokens"])
            reported_total += int(reported)
            estimated_total += estimated
            delta = (abs(Decimal(int(reported)) - Decimal(estimated))
                     / Decimal(estimated))
            if delta > worst_delta:
                worst_delta = delta
                worst_turn = turn
        aggregate_delta = (
            abs(Decimal(reported_total) - Decimal(estimated_total))
            / Decimal(estimated_total) if estimated_total > 0 else Decimal("0"))
        if (worst_delta > _COST_USAGE_DISCREPANCY_TOLERANCE
                or aggregate_delta > _COST_USAGE_DISCREPANCY_TOLERANCE):
            severity = ("high"
                        if (worst_delta >= Decimal("0.50")
                            or aggregate_delta >= Decimal("0.50"))
                        else "medium")
            drivers.append({
                "id": "usage_discrepancy",
                "severity": severity,
                "title": "Usage count discrepancy",
                "detail": (
                    f"Provider-reported token totals differ from the "
                    f"independent estimate by {aggregate_delta * 100:.1f}% "
                    f"overall (worst turn {worst_delta * 100:.1f}%, tolerance "
                    f"{float(_COST_USAGE_DISCREPANCY_TOLERANCE) * 100:.0f}%)."),
                "evidence": {
                    "reported_total_tokens": reported_total,
                    "estimated_total_tokens": estimated_total,
                    "total_relative_delta": round(float(aggregate_delta), 6),
                    "worst_turn_relative_delta": round(float(worst_delta), 6),
                    "tolerance": float(_COST_USAGE_DISCREPANCY_TOLERANCE),
                    "workload": (worst_turn or {}).get("workload", ""),
                },
            })
    return drivers


def _cost_zero_summary():
    return {
        "total_spend_usd": "0",
        "verified_tasks": 0,
        "effective_cost_per_verified_task": None,
        "effective_cost_multiplier": 0.0,
        "token_breakdown": {
            "fresh_input": 0,
            "cache_read": 0,
            "cache_write": 0,
            "visible_output": 0,
            "reasoning": 0,
        },
        "cache_hit_ratio": 0.0,
        "retry_overhead_usd": "0",
        "naive_list_price_usd": "0",
        "advertised_expectation_usd": "0",
        "hidden_drivers": [],
        "ledger_reconciliation": {
            "ledger_total_usd": "0",
            "computed_total_usd": "0",
            "reconciled": True,
            "exact_match": True,
            "cent_match": True,
            "difference_usd": "0",
            "receipt_count": 0,
            "root_task_id": "",
        },
    }


def _cost_refusal_result(reason, *, profile, model, fixture, hosted,
                         allow_hosted, cap_dec, detail_extra=None):
    guard = cost_guard_info(None, profile)
    guard.update({
        "allowed": False,
        "hosted": bool(hosted),
        "profile": str(profile or "default"),
        "reason": str(reason),
        "sends": 0,
        "live_calls": 0,
        "live_dispatch": False,
        "execution_mode": "recorded_replay",
    })
    result = {
        "schema": COST_BENCHMARK_SCHEMA,
        "label": COST_BENCHMARK_LABEL,
        "ok": False,
        "completed": False,
        "refused": True,
        "detail": str(reason),
        "fixture": str(fixture or "all"),
        "fixtures": [str(fixture or "all")],
        "profile": str(profile or "default"),
        "model": str(model or ""),
        "simulated": True,
        "hosted": bool(hosted),
        "sends": 0,
        "live_calls": 0,
        "live_dispatch": False,
        "execution_mode": "recorded_replay",
        "consent": {
            "allow_hosted": bool(allow_hosted),
            "max_cost_usd": (float(cap_dec) if cap_dec is not None else None),
            "enforced": False,
            "live_calls": 0,
            "sends": 0,
        },
        "guard": guard,
        "advertised_list_rates": {},
        "workloads": [],
        "summary": _cost_zero_summary(),
        "token_breakdown": _cost_zero_summary()["token_breakdown"],
        "hidden_drivers": [],
        "drivers": [],
    }
    if detail_extra:
        result.update(detail_extra)
    return result


def _record_cost_projected_spend(planned_turns, root_task_id, *,
                                 hosted_sends=False):
    """Reconcile exact per-turn settlement amounts via a real BillingLedger.

    ``hosted_sends`` is accepted for caller compatibility only and is always
    ignored: recorded/simulated replays never dispatch or mark wire posts.
    Settlement amounts are carried as exact Decimal values on ``AttemptCost``
    and the ledger's authoritative total is read from each settled entry's
    exact integer ``actual_micro_usd`` receipt field (never the float summary).
    """
    del hosted_sends  # recorded replays never dispatch
    from . import billing
    with tempfile.TemporaryDirectory(prefix="wp9804-cost-") as tmp:
        ledger_path = Path(tmp) / "ledger.json"
        ledger = billing.BillingLedger(
            ledger_path, root_task_id=root_task_id, strict=False)
        cfg_cache = {}
        for idx, turn in enumerate(planned_turns):
            rates = turn["rates"]
            model = turn["model"]
            key = (model, tuple(
                _cost_money_text(rates.get(k))
                for k in _COST_RATE_KEYS))
            quote_cfg = cfg_cache.get(key)
            if quote_cfg is None:
                quote_cfg = _cost_quote_cfg(model, rates)
                cfg_cache[key] = quote_cfg
            quote = billing.quote_attempt(
                quote_cfg,
                payload={"messages": [{
                    "role": "user",
                    "content": "wp9804 recorded fixture replay",
                }]},
                max_tokens=64,
                wire_model=model,
                endpoint=quote_cfg.base_url,
                root_task_id=root_task_id,
                child_id=turn["task_id"],
                attempt_id=f"{turn['attempt_id']}-t{turn['turn_index']}",
                request_id=f"{root_task_id}-{idx + 1:04d}",
                role="worker",
                project_id="wp9804",
            )
            pricing = turn["pricing"]
            settlement_usd = turn["settlement_usd"]
            settlement_micro = int(turn["settlement_micro_usd"])
            cost = billing.AttemptCost(
                actual_usd=settlement_usd,
                estimated_usd=_cost_money_text(settlement_usd),
                usage_reported=True,
                is_estimated=False,
                prompt_tokens=(int(turn["fresh_input"])
                               + int(turn["cache_read"])
                               + int(turn["cache_write"])),
                completion_tokens=int(turn["completion_tokens"]),
                fresh_input_tokens=int(turn["fresh_input"]),
                cached_tokens=int(turn["cache_read"]),
                cache_write_tokens=int(turn["cache_write"]),
                reasoning_tokens=int(turn["reasoning"]),
                provider_tool_usd="0",
                billing_mode=billing.BILLING_METERED_API,
                price_status=billing.PRICE_STATUS_KNOWN,
                input_cost_usd=_cost_money_text(pricing["input_cost_usd"]),
                output_cost_usd=_cost_money_text(pricing["output_cost_usd"]),
                cached_cost_usd=_cost_money_text(
                    pricing["cache_read_cost_usd"]),
                cache_write_cost_usd=_cost_money_text(
                    pricing["cache_write_cost_usd"]),
                reasoning_cost_usd=_cost_money_text(
                    pricing["reasoning_cost_usd"]),
                actual_micro_usd=settlement_micro,
                estimated_micro_usd=settlement_micro,
                usage_complete=True,
                usage_status="complete",
                provider_total_tokens=(int(turn["fresh_input"])
                                       + int(turn["cache_read"])
                                       + int(turn["cache_write"])
                                       + int(turn["completion_tokens"])),
            )
            reservation_id = ledger.reserve(quote)
            ledger.settle(reservation_id, cost, site="call", accepted=True)
        with ledger._locked_state(mutate=False) as raw_state:
            entries = [dict(e) for e in (raw_state.get("entries") or [])
                       if isinstance(e, dict)]
        settled = [
            e for e in entries
            if str(e.get("status") or "") == "settled"
            and str(e.get("billing_mode") or billing.BILLING_METERED_API)
            == billing.BILLING_METERED_API
        ]
        total_micro = sum(int(e.get("actual_micro_usd") or 0)
                          for e in settled)
        ledger_total = Decimal(total_micro) * _COST_MICRO
        return ledger_total, len(settled)


def _cost_profile_model(profile, cfg, fallback):
    if cfg is not None:
        info = _profile_endpoint_info(profile, cfg)
        model = str(info.get("model") or "").strip()
        if model:
            return model
    return str(fallback or "")


def _configured_profile_identity(cfg, profile):
    """Return ``(known, base_url, model)`` for one configured profile."""
    name = str(profile or "").strip()
    if cfg is None or not name:
        return False, "", ""
    profs = getattr(cfg, "profiles", None)
    profs = profs if isinstance(profs, dict) else {}
    active = str(getattr(cfg, "active_profile", "") or "")
    if name not in profs and name != active:
        return False, "", ""
    info = _profile_endpoint_info(name, cfg)
    return (True, str(info.get("base_url") or "").rstrip("/"),
            str(info.get("model") or "").strip())


def _persist_cost_evidence(report, *, cfg=None, profile="", measured_at=None):
    """Persist latest benchmark evidence bound to the benchmarked model only."""
    from . import fileio, modelcard
    summary_block = report.get("summary") or {}
    measured = measured_at or datetime.now(timezone.utc).isoformat(
        timespec="seconds")
    report_model = str(report.get("model") or "").strip()
    report_profile = str(report.get("profile") or "default").strip() or "default"
    requested_profile = str(profile or "").strip()
    matched_profile = False
    bound_name = ""
    base_url = ""
    if requested_profile:
        known, prof_base, prof_model = _configured_profile_identity(
            cfg, requested_profile)
        if known and report_model and prof_model == report_model:
            matched_profile = True
            bound_name = requested_profile
            base_url = prof_base
    if not matched_profile:
        if (report_profile not in ("", "default")
                and report_profile != requested_profile):
            bound_name = report_profile
        else:
            bound_name = f"fixture:{report_model or 'unknown'}"
        base_url = "http://127.0.0.1:9/v1"
    if not base_url:
        base_url = "http://127.0.0.1:9/v1"
    evidence = {
        "effective_multiplier": summary_block.get("effective_cost_multiplier"),
        "measured_at": measured,
        "workload_suite": str(report.get("fixture") or "all"),
        "simulated": bool(report.get("simulated", True)),
        "label": COST_BENCHMARK_LABEL,
        "schema": COST_BENCHMARK_SCHEMA,
        "fixture": str(report.get("fixture") or "all"),
        "profile": bound_name,
        "model": report_model,
        "bound_profile": bound_name,
        "matched_configured_profile": bool(matched_profile),
        "source": "measured_benchmark_evidence",
    }
    key = f"{base_url.rstrip('/')}|{report_model}"
    try:
        with modelcard._card_store_lock:
            cards = modelcard._load_all()
            existing = cards.get(key)
            card = dict(existing) if isinstance(existing, dict) else {
                "version": modelcard.CARD_VERSION,
                "key": key,
                "url": base_url,
                "model": report_model,
                "metadata_only": True,
            }
            existing_model = str(card.get("model") or "").strip()
            if not existing_model or existing_model == report_model:
                card["benchmark_efficiency"] = dict(evidence)
                card["measured_benchmark_evidence"] = dict(evidence)
                try:
                    modelcard.save_card(card)
                except OSError:
                    pass
            sidecar = modelcard._path().parent / "benchmark_evidence.json"
            data = {}
            try:
                loaded = json.loads(sidecar.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data = loaded
            except (OSError, ValueError):
                data = {}
            profiles = data.get("profiles")
            if not isinstance(profiles, dict):
                profiles = {}
            profiles[bound_name] = dict(evidence)
            cards_map = data.get("cards")
            if not isinstance(cards_map, dict):
                cards_map = {}
            cards_map[key] = dict(evidence)
            data["label"] = COST_BENCHMARK_LABEL
            data["profiles"] = profiles
            data["cards"] = cards_map
            try:
                fileio.write_bytes(
                    sidecar,
                    json.dumps(data, indent=2, sort_keys=True).encode("utf-8"))
            except OSError:
                pass
    except OSError:
        pass
    return evidence


def load_benchmark_evidence(cfg=None, profiles=None):
    """Read persisted benchmark evidence matched to requested profiles/models."""
    from . import modelcard
    collected = {}
    requested = []
    if profiles is not None:
        requested = [str(n).strip() for n in profiles if str(n or "").strip()]
    elif cfg is not None:
        profs = getattr(cfg, "profiles", None)
        if isinstance(profs, dict):
            requested = sorted(str(n) for n in profs)
        active = str(getattr(cfg, "active_profile", "") or "")
        if active and active not in requested:
            requested.append(active)
    if not requested:
        return {}
    expected = {}
    for name in requested:
        known, base_url, model = _configured_profile_identity(cfg, name)
        if cfg is not None:
            if not known or not model:
                expected[name] = (False, "", "")
            else:
                expected[name] = (True, base_url, model)
        else:
            expected[name] = (True, "", None)
    sidecar_path = modelcard._path().parent / "benchmark_evidence.json"
    try:
        sidecar = json.loads(sidecar_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        sidecar = {}
    if isinstance(sidecar, dict):
        raw_profiles = sidecar.get("profiles")
        if isinstance(raw_profiles, dict):
            for name in requested:
                ev = raw_profiles.get(name)
                if not isinstance(ev, dict):
                    continue
                usable, _base, exp_model = expected.get(
                    name, (False, "", ""))
                if not usable:
                    continue
                stored_model = str(ev.get("model") or "").strip()
                if cfg is not None and (
                        not stored_model or stored_model != exp_model):
                    continue
                merged = dict(ev)
                merged["label"] = COST_BENCHMARK_LABEL
                collected[name] = merged
    cards = modelcard._load_all()
    if cfg is not None:
        for name in requested:
            usable, base_url, exp_model = expected.get(
                name, (False, "", ""))
            if not usable or not exp_model or not base_url:
                continue
            key = f"{base_url}|{exp_model}"
            card = cards.get(key)
            if not isinstance(card, dict):
                continue
            card_model = str(card.get("model") or "").strip()
            if card_model and card_model != exp_model:
                continue
            ev = (card.get("measured_benchmark_evidence")
                  or card.get("benchmark_efficiency"))
            if not isinstance(ev, dict):
                continue
            stored_model = str(ev.get("model") or "").strip()
            if not stored_model or stored_model != exp_model:
                continue
            merged = dict(ev)
            merged["label"] = COST_BENCHMARK_LABEL
            collected.setdefault(name, merged)
    return collected


def benchmark_evidence_summary(report, *, measured_at=None):
    summary_block = report.get("summary") or {}
    return {
        "effective_multiplier": summary_block.get("effective_cost_multiplier"),
        "measured_at": measured_at or datetime.now(timezone.utc).isoformat(
            timespec="seconds"),
        "workload_suite": str(report.get("fixture") or "all"),
        "simulated": bool(report.get("simulated", True)),
        "label": COST_BENCHMARK_LABEL,
    }


def run_cost_benchmark(profile="", fixture=None, *, cfg=None,
                       allow_hosted=False, max_cost=None, persist=True,
                       measured_at=None):
    """Run the WP-9804 real-world vs advertised cost benchmark.

    Offline/recorded fixtures replay deterministically with zero provider
    network calls. Non-loopback hosted profiles are refused before dispatch
    with 0 sends unless ``allow_hosted`` is true AND a finite positive
    ``max_cost`` cap is supplied; an over-cap projected run is refused with
    0 sends before any dispatch.
    """
    profile = str(profile or "").strip()
    if fixture is None and (
            profile in COST_FIXTURE_NAMES
            or profile.lower().endswith(".json")):
        fixture, profile = profile, ""
    fixture_specs = normalize_cost_fixtures(fixture)
    offline_default = profile in ("", "default")
    if offline_default:
        profile = ""
    hosted = False if offline_default else profile_is_hosted(profile, cfg)
    fixture_display = ",".join(fixture_specs)
    fallback_model = _cost_profile_model(profile, cfg, "")
    explicit_cap = max_cost
    if explicit_cap is None and hosted and cfg is not None:
        explicit_cap = getattr(cfg, "max_cost", None)
    cap_dec, cap_err = _parse_cost_cap(explicit_cap)
    if max_cost is not None and cap_err:
        return _cost_refusal_result(
            cap_err, profile=profile, model=fallback_model,
            fixture=fixture_display, hosted=hosted,
            allow_hosted=allow_hosted, cap_dec=None)
    if hosted:
        if not allow_hosted:
            return _cost_refusal_result(
                "hosted profile/endpoint requires explicit consent "
                "(--allow-hosted / allow_hosted=true); refused before any "
                "dispatch (0 sends, 0 live calls made)",
                profile=profile, model=fallback_model,
                fixture=fixture_display, hosted=True,
                allow_hosted=False, cap_dec=cap_dec)
        if cap_dec is None:
            return _cost_refusal_result(
                "hosted profile/endpoint requires a finite max_cost cap > 0 "
                "USD (--max-cost / max_cost); refused before any dispatch "
                "(0 sends, 0 live calls made)",
                profile=profile, model=fallback_model,
                fixture=fixture_display, hosted=True,
                allow_hosted=bool(allow_hosted), cap_dec=None)

    model = ""
    advertised = {}
    advertised_by_fixture = {}
    all_tasks = []
    simulated_flags = []
    fixture_names = []
    for spec in fixture_specs:
        raw, fx_name = _load_cost_fixture_source(spec, cfg=cfg,
                                                 profile=profile)
        base_rates, meta = _resolve_cost_fixture_rates(raw, cfg, profile)
        fx_model = str(raw.get("model") or fallback_model
                       or "wp9804-fixture-model")
        if not model:
            model = fx_model
        simulated = bool(raw.get("simulated", True))
        simulated_flags.append(simulated)
        fixture_names.append(fx_name)
        tasks = _normalize_cost_fixture(
            raw, base_rates, fx_model, fx_name, simulated=simulated)
        adv_rates = base_rates
        if (adv_rates.get("input_per_mtok") is None
                or adv_rates.get("output_per_mtok") is None):
            adv_rates = tasks[0]["turns"][0]["rates"]
        adv_payload = _advertised_rates_payload(adv_rates, meta)
        if not advertised:
            advertised = adv_payload
        advertised_by_fixture[fx_name] = adv_payload
        all_tasks.extend((fx_name, task) for task in tasks)

    planned_turns = []
    for _fx_name, task in all_tasks:
        for turn in task["turns"]:
            priced = _cost_turn_pricing(turn)
            settlement_usd, settlement_micro = _cost_settlement_amount(
                priced["total_usd"])
            turn = dict(turn)
            turn["pricing"] = priced
            turn["settlement_usd"] = settlement_usd
            turn["settlement_micro_usd"] = settlement_micro
            planned_turns.append(turn)

    total_cost = sum((t["settlement_usd"] for t in planned_turns),
                     _COST_ZERO)
    total_naive = sum((t["pricing"]["naive_usd"] for t in planned_turns),
                      _COST_ZERO)
    total_reasoning_cost = sum(
        (t["pricing"]["reasoning_cost_usd"] for t in planned_turns),
        _COST_ZERO)

    # Hard cap preflight: abort before dispatch with 0 sends if the next
    # quote (or the whole projected suite) would exceed the remaining cap.
    if cap_dec is not None:
        remaining = cap_dec
        for turn in planned_turns:
            quote_cost = turn["settlement_usd"]
            if quote_cost > remaining:
                return _cost_refusal_result(
                    f"cost cap ${_cost_money_text(cap_dec)} USD exceeded: "
                    f"next quote ${_cost_money_text(quote_cost)} USD with "
                    f"${_cost_money_text(remaining)} USD remaining; refused "
                    "before dispatch (0 sends, 0 live calls made)",
                    profile=profile, model=model, fixture=fixture_display,
                    hosted=hosted, allow_hosted=bool(allow_hosted),
                    cap_dec=cap_dec,
                    detail_extra={
                        "projected_cost_usd": _cost_money_text(total_cost),
                        "max_cost_usd": _cost_money_text(cap_dec),
                    })
            remaining -= quote_cost

    fixture_label = ",".join(fixture_names) if len(fixture_names) > 1 \
        else fixture_names[0]
    profile_label = profile or "default"
    root_task_id = "wp9804-cost-" + _sha_text(
        f"{profile_label}|{fixture_label}|{model}")[:16]
    ledger_total, receipt_count = _record_cost_projected_spend(
        planned_turns, root_task_id, hosted_sends=False)

    # Group per workload/task for the report rows and per-workload drivers.
    task_map = {}
    task_order = []
    for turn in planned_turns:
        key = (turn.get("fixture") or "", turn["task_id"], turn["workload"])
        if key not in task_map:
            task_map[key] = {
                "task_id": turn["task_id"],
                "workload": turn["workload"],
                "fixture": turn.get("fixture") or fixture_label,
                "verified": bool(turn.get("verified", True)),
                "turns": [],
            }
            task_order.append(key)
        task_map[key]["turns"].append(turn)

    workloads = []
    for key in task_order:
        entry = task_map[key]
        task_turns = entry["turns"]
        tokens = {
            "fresh_input": sum(int(t["fresh_input"]) for t in task_turns),
            "cache_read": sum(int(t["cache_read"]) for t in task_turns),
            "cache_write": sum(int(t["cache_write"]) for t in task_turns),
            "visible_output": sum(int(t["visible_output"])
                                  for t in task_turns),
            "reasoning": sum(int(t["reasoning"]) for t in task_turns),
        }
        spend = sum((t["settlement_usd"] for t in task_turns),
                    _COST_ZERO)
        naive = sum((t["pricing"]["naive_usd"] for t in task_turns),
                    _COST_ZERO)
        retry_spend = sum(
            (t["settlement_usd"] for t in task_turns
             if t.get("retry") or t.get("repair")), _COST_ZERO)
        input_total = (tokens["fresh_input"] + tokens["cache_read"]
                       + tokens["cache_write"])
        hit_ratio = (float(Decimal(tokens["cache_read"])
                           / Decimal(input_total))
                     if input_total > 0 else 0.0)
        multiplier = (float(spend / naive) if naive > 0 else 0.0)
        workload_drivers = _detect_cost_drivers(
            task_turns, total_cost=spend, total_naive=naive,
            total_reasoning_cost=sum(
                (t["pricing"]["reasoning_cost_usd"] for t in task_turns),
                _COST_ZERO))
        workloads.append({
            "id": entry["workload"],
            "workload": entry["workload"],
            "task_id": entry["task_id"],
            "title": _COST_WORKLOAD_TITLES.get(
                entry["workload"], entry["workload"]),
            "fixture": entry["fixture"],
            "verified": bool(entry["verified"]),
            "total_spend_usd": _cost_money_text(spend),
            "effective_cost_multiplier": round(multiplier, 6),
            "naive_list_price_usd": _cost_money_text(naive),
            "advertised_expectation_usd": _cost_money_text(naive),
            "token_breakdown": tokens,
            "cache_hit_ratio": round(hit_ratio, 6),
            "retry_overhead_usd": _cost_money_text(retry_spend),
            "requests": sum(int(t["requests"]) for t in task_turns),
            "turns": len(task_turns),
            "max_prompt_tokens": max(int(t["prompt_tokens"])
                                     for t in task_turns),
            "hidden_drivers": [d["id"] for d in workload_drivers],
        })

    verified_tasks = sum(1 for key in task_order
                         if task_map[key]["verified"])
    token_breakdown = {
        "fresh_input": sum(int(t["fresh_input"]) for t in planned_turns),
        "cache_read": sum(int(t["cache_read"]) for t in planned_turns),
        "cache_write": sum(int(t["cache_write"]) for t in planned_turns),
        "visible_output": sum(int(t["visible_output"])
                              for t in planned_turns),
        "reasoning": sum(int(t["reasoning"]) for t in planned_turns),
    }
    input_total = (token_breakdown["fresh_input"]
                   + token_breakdown["cache_read"]
                   + token_breakdown["cache_write"])
    cache_hit_ratio = (round(float(Decimal(token_breakdown["cache_read"])
                                   / Decimal(input_total)), 6)
                       if input_total > 0 else 0.0)
    retry_overhead = sum(
        (t["settlement_usd"] for t in planned_turns
         if t.get("retry") or t.get("repair")), _COST_ZERO)
    multiplier_dec = (total_cost / total_naive if total_naive > 0
                      else _COST_ZERO)
    effective_per_task = (
        (total_cost / Decimal(verified_tasks)).quantize(
            Decimal("0.000001"), rounding=ROUND_HALF_UP)
        if verified_tasks > 0 else None)
    computed_total = total_cost
    ledger_cent = ledger_total.quantize(_COST_CENT, rounding=ROUND_HALF_UP)
    computed_cent = computed_total.quantize(_COST_CENT,
                                            rounding=ROUND_HALF_UP)
    diff = ledger_total - computed_total
    reconciled = bool(ledger_total == computed_total)
    ledger_reconciliation = {
        "ledger_total_usd": _cost_money_text(ledger_total),
        "computed_total_usd": _cost_money_text(computed_total),
        "reconciled": reconciled,
        "exact_match": reconciled,
        "cent_match": bool(ledger_cent == computed_cent),
        "receipt_count": int(receipt_count),
        "root_task_id": root_task_id,
        "difference_usd": "0" if reconciled else _cost_money_text(diff),
        "ledger_cent_usd": _cost_money_text(ledger_cent),
        "computed_cent_usd": _cost_money_text(computed_cent),
    }
    hidden_drivers = _detect_cost_drivers(
        planned_turns, total_cost=total_cost, total_naive=total_naive,
        total_reasoning_cost=total_reasoning_cost)
    if len(fixture_names) > 1:
        driver_order = (
            "cache_read_dominance", "reasoning_inflation",
            "uncached_rebuilds", "tool_turn_churn", "long_context_cliff",
            "usage_discrepancy",
        )
        severity_rank = {"low": 1, "medium": 2, "high": 3}
        merged_drivers = {d["id"]: d for d in hidden_drivers}
        for fx_name in fixture_names:
            fx_turns = [t for t in planned_turns
                        if (t.get("fixture") or "") == fx_name]
            if not fx_turns:
                continue
            fx_cost = sum((t["settlement_usd"] for t in fx_turns),
                          _COST_ZERO)
            fx_naive = sum((t["pricing"]["naive_usd"] for t in fx_turns),
                           _COST_ZERO)
            fx_reason = sum(
                (t["pricing"]["reasoning_cost_usd"] for t in fx_turns),
                _COST_ZERO)
            for driver in _detect_cost_drivers(
                    fx_turns, total_cost=fx_cost, total_naive=fx_naive,
                    total_reasoning_cost=fx_reason):
                prev = merged_drivers.get(driver["id"])
                if prev is None or severity_rank.get(
                        driver.get("severity"), 0) > severity_rank.get(
                            prev.get("severity"), 0):
                    merged_drivers[driver["id"]] = driver
        hidden_drivers = [
            merged_drivers[driver_id] for driver_id in driver_order
            if driver_id in merged_drivers
        ]
    summary_block = {
        "total_spend_usd": _cost_money_text(total_cost),
        "verified_tasks": int(verified_tasks),
        "effective_cost_per_verified_task": (
            _cost_money_text(effective_per_task)
            if effective_per_task is not None else None),
        "effective_cost_multiplier": round(float(multiplier_dec), 6),
        "token_breakdown": token_breakdown,
        "cache_hit_ratio": cache_hit_ratio,
        "retry_overhead_usd": _cost_money_text(retry_overhead),
        "naive_list_price_usd": _cost_money_text(total_naive),
        "advertised_expectation_usd": _cost_money_text(total_naive),
        "hidden_drivers": hidden_drivers,
        "ledger_reconciliation": ledger_reconciliation,
    }
    report = {
        "schema": COST_BENCHMARK_SCHEMA,
        "label": COST_BENCHMARK_LABEL,
        "ok": True,
        "refused": False,
        "fixture": fixture_label,
        "fixtures": list(fixture_names),
        "profile": profile_label,
        "model": model,
        "simulated": bool(all(simulated_flags)) if simulated_flags else True,
        "hosted": bool(hosted),
        "sends": 0,
        "live_calls": 0,
        "live_dispatch": False,
        "execution_mode": "recorded_replay",
        "advertised_list_rates": advertised,
        "advertised_list_rates_by_fixture": advertised_by_fixture,
        "workloads": workloads,
        "summary": summary_block,
        "token_breakdown": token_breakdown,
        "hidden_drivers": hidden_drivers,
        "drivers": hidden_drivers,
        "guard": {
            "allowed": True,
            "hosted": bool(hosted),
            "allow_hosted": bool(allow_hosted),
            "max_cost_usd": (_cost_money_text(cap_dec)
                             if cap_dec is not None else None),
            "sends": 0,
            "live_calls": 0,
            "live_dispatch": False,
            "execution_mode": "recorded_replay",
        },
    }
    if persist:
        _persist_cost_evidence(report, cfg=cfg, profile=profile,
                               measured_at=measured_at)
    return report


def bench_cost(profile="", fixture=None, **kwargs):
    """Alias for :func:`run_cost_benchmark`."""
    return run_cost_benchmark(profile=profile, fixture=fixture, **kwargs)


DEFAULT_COST_FIXTURE = "all"
run_cost_benchmark_report = run_cost_benchmark
run_cost_report = run_cost_benchmark
cost_benchmark = run_cost_benchmark


def render_cost_json(report, *, indent=2):
    """Deterministic JSON export of one wp9804.cost_benchmark.v1 report."""
    return json.dumps(report, indent=indent, default=str, ensure_ascii=False)


def render_cost_text(report):
    """Human-readable cost benchmark table (ASCII, cp1252-safe)."""
    data = report if isinstance(report, dict) else {}
    summary = data.get("summary") or {}
    lines = [
        f"WP-9804 real-world vs advertised cost benchmark "
        f"({data.get('schema', COST_BENCHMARK_SCHEMA)})",
        f"label: {data.get('label', COST_BENCHMARK_LABEL)}",
        f"fixture: {data.get('fixture', '')}  profile: "
        f"{data.get('profile', '')}  model: {data.get('model', '')}  "
        f"simulated: {data.get('simulated')}  sends: {data.get('sends', 0)}",
    ]
    if data.get("refused"):
        lines.append(f"REFUSED: {data.get('detail', '')} (0 sends)")
        return "\n".join(lines)
    rates = data.get("advertised_list_rates") or {}
    lines.append(
        "advertised list rates ($/Mtok): "
        f"input={rates.get('input_per_mtok')} "
        f"output={rates.get('output_per_mtok')} "
        f"cache_read={rates.get('cache_read_per_mtok')} "
        f"cache_write={rates.get('cache_write_per_mtok')} "
        f"reasoning={rates.get('reasoning_per_mtok')}")
    lines.append(
        "summary: total_spend_usd="
        f"{summary.get('total_spend_usd')} verified_tasks="
        f"{summary.get('verified_tasks')} "
        f"effective_cost_per_verified_task="
        f"{summary.get('effective_cost_per_verified_task')} "
        f"effective_cost_multiplier="
        f"{summary.get('effective_cost_multiplier')} "
        f"cache_hit_ratio={summary.get('cache_hit_ratio')} "
        f"retry_overhead_usd={summary.get('retry_overhead_usd')} "
        f"naive_list_price_usd={summary.get('naive_list_price_usd')}")
    tokens = summary.get("token_breakdown") or {}
    lines.append(
        "tokens: fresh_input={} cache_read={} cache_write={} "
        "visible_output={} reasoning={}".format(
            tokens.get("fresh_input", 0), tokens.get("cache_read", 0),
            tokens.get("cache_write", 0), tokens.get("visible_output", 0),
            tokens.get("reasoning", 0)))
    rec = summary.get("ledger_reconciliation") or {}
    lines.append(
        "ledger: ledger_total_usd={} computed_total_usd={} reconciled={} "
        "receipt_count={} root_task_id={}".format(
            rec.get("ledger_total_usd"), rec.get("computed_total_usd"),
            rec.get("reconciled"), rec.get("receipt_count"),
            rec.get("root_task_id")))
    lines.append("")
    lines.append(
        "Workloads:")
    lines.append(
        "  workload                          verified  spend_usd  "
        "multiplier  cache_hit  retry_usd  requests  turns")
    for row in data.get("workloads") or []:
        lines.append(
            "  {:<32}  {:<8}  {:<9}  {:<10}  {:<9}  {:<9}  {:<8}  "
            "{}".format(
                str(row.get("workload") or row.get("id") or "")[:32],
                "yes" if row.get("verified") else "no",
                str(row.get("total_spend_usd", "")),
                str(row.get("effective_cost_multiplier", "")),
                str(row.get("cache_hit_ratio", "")),
                str(row.get("retry_overhead_usd", "")),
                str(row.get("requests", "")),
                str(row.get("turns", "")),
            ))
    drivers = summary.get("hidden_drivers") or []
    lines.append("")
    if drivers:
        lines.append("Hidden cost drivers:")
        for driver in drivers:
            lines.append(
                f"  - [{driver.get('severity', '')}] {driver.get('id', '')}: "
                f"{driver.get('title', '')} -- {driver.get('detail', '')}")
    else:
        lines.append("Hidden cost drivers: none")
    return "\n".join(lines)


def render_cost_csv(report):
    """Deterministic CSV flattening summary + workload rows.

    One fixed header row so the output parses cleanly with csv.DictReader.
    """
    data = report if isinstance(report, dict) else {}
    summary = data.get("summary") or {}
    rates = data.get("advertised_list_rates") or {}
    tokens = summary.get("token_breakdown") or {}
    rec = summary.get("ledger_reconciliation") or {}
    drivers = summary.get("hidden_drivers") or []
    driver_ids = ";".join(str(d.get("id") or "") for d in drivers)
    fields = [
        "record_type", "schema", "label", "fixture", "profile", "model",
        "simulated", "refused", "sends", "live_calls",
        "advertised_input_per_mtok", "advertised_output_per_mtok",
        "advertised_cache_read_per_mtok",
        "advertised_cache_write_per_mtok",
        "advertised_reasoning_per_mtok",
        "workload", "task_id", "verified", "total_spend_usd",
        "effective_cost_multiplier", "naive_list_price_usd",
        "cache_hit_ratio", "retry_overhead_usd",
        "fresh_input", "cache_read", "cache_write", "visible_output",
        "reasoning", "requests", "turns", "max_prompt_tokens",
        "summary_total_spend_usd", "summary_verified_tasks",
        "summary_effective_cost_per_verified_task",
        "summary_effective_cost_multiplier",
        "summary_cache_hit_ratio", "summary_retry_overhead_usd",
        "summary_naive_list_price_usd",
        "ledger_total_usd", "computed_total_usd", "ledger_reconciled",
        "receipt_count", "root_task_id", "hidden_drivers",
    ]
    out = io.StringIO(newline="")
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(fields)
    base = {
        "schema": COST_BENCHMARK_SCHEMA,
        "label": data.get("label", COST_BENCHMARK_LABEL),
        "fixture": data.get("fixture", ""),
        "profile": data.get("profile", ""),
        "model": data.get("model", ""),
        "simulated": data.get("simulated", True),
        "refused": data.get("refused", False),
        "sends": data.get("sends", 0),
        "live_calls": data.get("live_calls", 0),
        "advertised_input_per_mtok": rates.get("input_per_mtok", ""),
        "advertised_output_per_mtok": rates.get("output_per_mtok", ""),
        "advertised_cache_read_per_mtok": rates.get(
            "cache_read_per_mtok", ""),
        "advertised_cache_write_per_mtok": rates.get(
            "cache_write_per_mtok", ""),
        "advertised_reasoning_per_mtok": rates.get(
            "reasoning_per_mtok", ""),
        "summary_total_spend_usd": summary.get("total_spend_usd", "0"),
        "summary_verified_tasks": summary.get("verified_tasks", 0),
        "summary_effective_cost_per_verified_task": summary.get(
            "effective_cost_per_verified_task", ""),
        "summary_effective_cost_multiplier": summary.get(
            "effective_cost_multiplier", ""),
        "summary_cache_hit_ratio": summary.get("cache_hit_ratio", ""),
        "summary_retry_overhead_usd": summary.get(
            "retry_overhead_usd", "0"),
        "summary_naive_list_price_usd": summary.get(
            "naive_list_price_usd", "0"),
        "ledger_total_usd": rec.get("ledger_total_usd", "0"),
        "computed_total_usd": rec.get("computed_total_usd", "0"),
        "ledger_reconciled": rec.get("reconciled", ""),
        "receipt_count": rec.get("receipt_count", 0),
        "root_task_id": rec.get("root_task_id", ""),
        "hidden_drivers": driver_ids,
    }
    summary_row = dict(base)
    summary_row.update({
        "record_type": "summary",
        "workload": "",
        "task_id": "",
        "verified": "",
        "total_spend_usd": summary.get("total_spend_usd", "0"),
        "effective_cost_multiplier": summary.get(
            "effective_cost_multiplier", ""),
        "naive_list_price_usd": summary.get("naive_list_price_usd", "0"),
        "cache_hit_ratio": summary.get("cache_hit_ratio", ""),
        "retry_overhead_usd": summary.get("retry_overhead_usd", "0"),
        "fresh_input": tokens.get("fresh_input", 0),
        "cache_read": tokens.get("cache_read", 0),
        "cache_write": tokens.get("cache_write", 0),
        "visible_output": tokens.get("visible_output", 0),
        "reasoning": tokens.get("reasoning", 0),
        "requests": "",
        "turns": "",
        "max_prompt_tokens": "",
    })
    writer.writerow([summary_row.get(name, "") for name in fields])
    for row in data.get("workloads") or []:
        row_tokens = row.get("token_breakdown") or {}
        out_row = dict(base)
        out_row.update({
            "record_type": "workload",
            "workload": row.get("workload") or row.get("id") or "",
            "task_id": row.get("task_id", ""),
            "verified": row.get("verified", ""),
            "total_spend_usd": row.get("total_spend_usd", ""),
            "effective_cost_multiplier": row.get(
                "effective_cost_multiplier", ""),
            "naive_list_price_usd": row.get("naive_list_price_usd", ""),
            "cache_hit_ratio": row.get("cache_hit_ratio", ""),
            "retry_overhead_usd": row.get("retry_overhead_usd", "0"),
            "fresh_input": row_tokens.get("fresh_input", 0),
            "cache_read": row_tokens.get("cache_read", 0),
            "cache_write": row_tokens.get("cache_write", 0),
            "visible_output": row_tokens.get("visible_output", 0),
            "reasoning": row_tokens.get("reasoning", 0),
            "requests": row.get("requests", ""),
            "turns": row.get("turns", ""),
            "max_prompt_tokens": row.get("max_prompt_tokens", ""),
            "hidden_drivers": ";".join(row.get("hidden_drivers") or []),
        })
        writer.writerow([out_row.get(name, "") for name in fields])
    return out.getvalue()


def cost_export_content(report, fmt="json"):
    fmt = str(fmt or "json").strip().lower()
    if fmt == "json":
        return render_cost_json(report)
    if fmt == "csv":
        return render_cost_csv(report)
    if fmt in ("text", "txt", "md"):
        return render_cost_text(report)
    raise ValueError("format must be 'text', 'json' or 'csv'")


def export_cost_report(report, path, *, fmt=None):
    """Atomically write a cost benchmark export with explicit UTF-8/LF."""
    from . import fileio
    target = Path(path).expanduser()
    chosen = str(fmt or "").strip().lower()
    suffix = target.suffix.lower()
    if suffix == ".csv":
        chosen = "csv"
    elif suffix == ".json":
        chosen = "json"
    elif not chosen or chosen not in ("text", "txt", "md", "json", "csv"):
        chosen = "text"
    content = cost_export_content(report, chosen)
    fileio.write(target, content,
                 fileio.TextStyle(newline="\n", encoding="utf-8"))
    return target


__all__ = [
    "MANIFEST_SCHEMA", "TRIAL_SCHEMA", "REPORT_SCHEMA",
    "CONDITIONS", "CONDITION_IDS", "CACHE_REGIMES",
    "WORK_STRATA", "LENGTH_STRATA", "MODE_STRATA",
    "default_representative_tasks", "build_manifest", "validate_manifest",
    "seeded_schedule", "simulate_trial", "trial_receipts_from_ledger",
    "verify_grading_isolation", "aggregate_report", "evaluate_adoption",
    "render_report", "economy_readiness",
    "COST_BENCHMARK_SCHEMA", "COST_FIXTURE_SCHEMA", "COST_BENCHMARK_LABEL",
    "COST_WORKLOADS", "COST_FIXTURE_NAMES", "COST_FIXTURES",
    "list_cost_fixtures", "validate_cost_fixture", "normalize_cost_fixtures",
    "cost_guard_info", "profile_is_hosted", "bench_cost", "run_cost_benchmark",
    "run_cost_benchmark_report", "run_cost_report", "cost_benchmark",
    "DEFAULT_COST_FIXTURE", "render_cost_json", "render_cost_text",
    "render_cost_csv",
    "cost_export_content", "export_cost_report", "benchmark_evidence_summary",
    "load_benchmark_evidence",
]