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

import hashlib
import json
import math
import random
from decimal import Decimal, ROUND_HALF_UP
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


__all__ = [
    "MANIFEST_SCHEMA", "TRIAL_SCHEMA", "REPORT_SCHEMA",
    "CONDITIONS", "CONDITION_IDS", "CACHE_REGIMES",
    "WORK_STRATA", "LENGTH_STRATA", "MODE_STRATA",
    "default_representative_tasks", "build_manifest", "validate_manifest",
    "seeded_schedule", "simulate_trial", "trial_receipts_from_ledger",
    "verify_grading_isolation", "aggregate_report", "evaluate_adoption",
    "render_report", "economy_readiness",
]