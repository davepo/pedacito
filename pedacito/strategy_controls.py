"""WP-9505 05a: measured controls for small-model completion.

Every optimization that changes how a local 4B/9B model plans, retrieves,
budgets its context, recovers from failures, tunes memory headroom or prunes
its tool schema is named in one registry. Experiments run the baseline plus
each *single* change before any combination, so a combined win cannot hide a
regressed or unmeasured component.

The five v0.9.3 optimization kill-switches stay opt-in (``False``) by default.
Dynamic tool schema pruning is the existing default-on control; it is rolled
back only when a measured live report shows it is ineffective or regresses a
required case. A simulated/offline report can exercise the policy machinery
but never promotes or rolls back a default on its own.

Public API:
  * :func:`control_catalog` / :data:`CONTROLS` -- the measured controls.
  * :func:`build_control_arms` -- baseline, isolated singles, then combination.
  * :func:`apply_control_arm` -- clone a config with exactly one arm's values.
  * :func:`run_control_matrix` -- execute a runner over every arm/case/dimension.
  * :func:`evaluate_control_report` -- per-change and combination gate.
  * :func:`default_control_policy` -- JSON/file-friendly entry point.
"""

from __future__ import annotations

import copy
import json
import math
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

SCHEMA_VERSION = 1
WORK_PACKAGE = "WP-9505"
SLICE = "05a"

BASELINE_ARM = "baseline"
SINGLE_PREFIX = "single:"
COMBINATION_PREFIX = "combination:"

LIVE_BACKEND = "live"
SIMULATED_BACKEND = "simulated"

# Acceptance cases required before any control can be promoted or rolled back.
# Callers may narrow/extend these explicitly, but the defaults mirror the
# WP-9505 acceptance matrix: the 4B/9B defects, compaction/prefix stability,
# single-GPU delegation and the repeated-action/false-completion safeguards.
REQUIRED_ACCEPTANCE_CASES: tuple[str, ...] = (
    "4b_wrapped_step_completion",
    "9b_result_truth",
    "compaction_prefix_stability",
    "single_gpu_delegation",
    "multi_file_edit",
    "ambiguous_clarification",
    "stale_test_detection",
    "interruption_recovery",
    "false_completion_rejection",
    "preserve_good_edits",
    "repeated_action_blocker",
    "unrelated_green_rejected",
)

DEFAULT_REQUIRED_TIERS: tuple[str, ...] = ("4B", "9B")
DEFAULT_REQUIRED_CONTEXTS: tuple[int, ...] = (8192, 16384)
DEFAULT_MIN_REPETITIONS = 3
DEFAULT_MIN_EFFICIENCY_GAIN = 0.05
DEFAULT_MAX_INTERVENTION_DELTA = 0.0


@dataclass(frozen=True)
class ControlSpec:
    """One isolated change that can be measured against the baseline."""

    control_id: str
    category: str
    config_key: str
    baseline: Any
    treatment: Any
    default: Any
    description: str

    @property
    def treatment_is_default(self) -> bool:
        return self.treatment == self.default

    @property
    def opt_in(self) -> bool:
        return not self.treatment_is_default

    def to_dict(self) -> dict[str, Any]:
        return {
            "control_id": self.control_id,
            "category": self.category,
            "config_key": self.config_key,
            "baseline": self.baseline,
            "treatment": self.treatment,
            "default": self.default,
            "treatment_is_default": self.treatment_is_default,
            "opt_in": self.opt_in,
            "description": self.description,
        }


CONTROLS: dict[str, ControlSpec] = {
    "execution_strategy": ControlSpec(
        control_id="execution_strategy",
        category="execution strategy",
        config_key="execution_mode",
        baseline="two_phase",
        treatment="interleaved",
        default="auto",
        description=("compare the two-phase ladder with the native "
                     "interleaved tool loop on the same model and task"),
    ),
    "adaptive_execution": ControlSpec(
        control_id="adaptive_execution",
        category="execution strategy",
        config_key="adaptive_execution",
        baseline=False,
        treatment=True,
        default=False,
        description=("deterministic task-profile strategy selection and "
                     "oscillation/no-progress guards (WP-9310)"),
    ),
    "retrieval_dep_links": ControlSpec(
        control_id="retrieval_dep_links",
        category="retrieval",
        config_key="retrieval_dep_links",
        baseline=False,
        treatment=True,
        default=False,
        description=("dependency-link enrichment during repository "
                     "retrieval (WP-9311)"),
    ),
    "dynamic_tool_pruning": ControlSpec(
        control_id="dynamic_tool_pruning",
        category="tool pruning",
        config_key="dynamic_tool_pruning",
        baseline=False,
        treatment=True,
        default=True,
        description=("omit stale, task-irrelevant optional tools from the "
                     "prompt schema (existing default-on control)"),
    ),
    "failure_recovery_v2": ControlSpec(
        control_id="failure_recovery_v2",
        category="recovery",
        config_key="failure_recovery_v2",
        baseline=False,
        treatment=True,
        default=False,
        description=("structured failure taxonomy and recovery routing "
                     "(WP-9312)"),
    ),
    "context_budget_v2": ControlSpec(
        control_id="context_budget_v2",
        category="context budgeting",
        config_key="context_budget_v2",
        baseline=False,
        treatment=True,
        default=False,
        description=("dynamic 8K/16K context budget compartments and prefix "
                     "verification (WP-9311)"),
    ),
    "inference_headroom_v2": ControlSpec(
        control_id="inference_headroom_v2",
        category="headroom",
        config_key="inference_headroom_v2",
        baseline=False,
        treatment=True,
        default=False,
        description=("local inference headroom sizing, telemetry and OOM "
                     "retry reconciliation (WP-9313)"),
    ),
}

CONTROL_IDS: tuple[str, ...] = tuple(CONTROLS)


@dataclass(frozen=True)
class ControlArm:
    """One experiment arm: baseline, one single change, or a combination."""

    arm_id: str
    kind: str
    controls: Mapping[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "arm_id": self.arm_id,
            "kind": self.kind,
            "controls": dict(self.controls),
        }


@dataclass(frozen=True)
class ControlCriterion:
    """One pass/fail gate criterion."""

    name: str
    passed: bool
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "passed": self.passed,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class ControlDecision:
    """Measured-default decision for one isolated control."""

    control_id: str
    status: str
    action: str
    treatment_is_default: bool
    criteria: tuple[ControlCriterion, ...] = ()
    reasons: tuple[str, ...] = ()

    @property
    def passed(self) -> bool:
        return all(c.passed for c in self.criteria)

    @property
    def criteria_by_name(self) -> dict[str, ControlCriterion]:
        return {c.name: c for c in self.criteria}

    def to_dict(self) -> dict[str, Any]:
        return {
            "control_id": self.control_id,
            "status": self.status,
            "action": self.action,
            "treatment_is_default": self.treatment_is_default,
            "passed": self.passed,
            "criteria": [c.to_dict() for c in self.criteria],
            "reasons": list(self.reasons),
        }


@dataclass(frozen=True)
class CombinationDecision:
    """Measured-default decision for one combination arm."""

    arm_id: str
    status: str
    action: str
    members: tuple[str, ...] = ()
    criteria: tuple[ControlCriterion, ...] = ()
    reasons: tuple[str, ...] = ()

    @property
    def passed(self) -> bool:
        return all(c.passed for c in self.criteria)

    def to_dict(self) -> dict[str, Any]:
        return {
            "arm_id": self.arm_id,
            "status": self.status,
            "action": self.action,
            "members": list(self.members),
            "passed": self.passed,
            "criteria": [c.to_dict() for c in self.criteria],
            "reasons": list(self.reasons),
        }


@dataclass(frozen=True)
class ControlPolicyDecision:
    """The complete per-change and combination policy verdict."""

    backend: str
    evidence_ok: bool
    controls: tuple[ControlDecision, ...] = ()
    combinations: tuple[CombinationDecision, ...] = ()
    promote: tuple[str, ...] = ()
    roll_back: tuple[str, ...] = ()
    retain_opt_in: tuple[str, ...] = ()
    keep_default: tuple[str, ...] = ()
    reasons: tuple[str, ...] = ()

    @property
    def controls_by_id(self) -> dict[str, ControlDecision]:
        return {c.control_id: c for c in self.controls}

    @property
    def combinations_by_id(self) -> dict[str, CombinationDecision]:
        return {c.arm_id: c for c in self.combinations}

    def to_dict(self) -> dict[str, Any]:
        return {
            "backend": self.backend,
            "evidence_ok": self.evidence_ok,
            "controls": [c.to_dict() for c in self.controls],
            "combinations": [c.to_dict() for c in self.combinations],
            "promote": list(self.promote),
            "roll_back": list(self.roll_back),
            "retain_opt_in": list(self.retain_opt_in),
            "keep_default": list(self.keep_default),
            "reasons": list(self.reasons),
        }


# --------------------------------------------------------------------------- #
# Config isolation
# --------------------------------------------------------------------------- #

def control_catalog() -> list[dict[str, Any]]:
    """Return the JSON-safe registry, in stable experiment order."""
    return [CONTROLS[control_id].to_dict() for control_id in CONTROL_IDS]


def single_arm_id(control_id: str) -> str:
    _require_control(control_id)
    return f"{SINGLE_PREFIX}{control_id}"


def combination_arm_id(control_ids: Sequence[str]) -> str:
    ids = tuple(str(c) for c in control_ids)
    for control_id in ids:
        _require_control(control_id)
    return f"{COMBINATION_PREFIX}{'+'.join(ids)}"


def _require_control(control_id: str) -> ControlSpec:
    spec = CONTROLS.get(str(control_id or ""))
    if spec is None:
        known = ", ".join(CONTROL_IDS)
        raise ValueError(
            f"unknown measured control {control_id!r}; expected one of {known}")
    return spec


def baseline_values() -> dict[str, Any]:
    """The measured-control baseline config values keyed by control id."""
    return {cid: CONTROLS[cid].baseline for cid in CONTROL_IDS}


def snapshot_controls(cfg: Any) -> dict[str, Any]:
    """The current value of every measured control in ``cfg``."""
    return {
        cid: getattr(cfg, CONTROLS[cid].config_key, CONTROLS[cid].baseline)
        for cid in CONTROL_IDS
    }


def build_control_arms(
    control_ids: Sequence[str] | None = None,
    *,
    include_combination: bool = True,
    combination_ids: Sequence[str] | None = None,
) -> tuple[ControlArm, ...]:
    """Baseline, each isolated single-change arm, then the combination arm.

    The ordering is part of the contract: every single change is measured on
    its own before a combination is evaluated.
    """
    ids = tuple(control_ids) if control_ids is not None else CONTROL_IDS
    for control_id in ids:
        _require_control(control_id)
    if not ids:
        raise ValueError("at least one measured control id is required")
    # Preserve the caller's order while dropping duplicates.
    unique_ids = tuple(dict.fromkeys(ids))
    arms = [ControlArm(BASELINE_ARM, "baseline", {})]
    for control_id in unique_ids:
        spec = _require_control(control_id)
        arms.append(ControlArm(
            single_arm_id(control_id), "single",
            {control_id: spec.treatment}))
    if include_combination:
        combo = tuple(combination_ids) if combination_ids is not None \
            else unique_ids
        for control_id in combo:
            _require_control(control_id)
        if combo:
            arms.append(ControlArm(
                combination_arm_id(combo), "combination",
                {control_id: CONTROLS[control_id].treatment
                 for control_id in combo}))
    return tuple(arms)


def resolve_control_arm(arm: str | ControlArm) -> ControlArm:
    """Resolve an arm id (or already-built :class:`ControlArm`)."""
    if isinstance(arm, ControlArm):
        for control_id in arm.controls:
            _require_control(control_id)
        return arm
    text = str(arm or "").strip()
    if not text or text == BASELINE_ARM:
        return ControlArm(BASELINE_ARM, "baseline", {})
    if text.startswith(SINGLE_PREFIX):
        control_id = text[len(SINGLE_PREFIX):].strip()
        spec = _require_control(control_id)
        return ControlArm(
            single_arm_id(control_id), "single",
            {control_id: spec.treatment})
    if text.startswith(COMBINATION_PREFIX):
        raw = text[len(COMBINATION_PREFIX):].strip()
        ids = tuple(part.strip() for part in raw.split("+") if part.strip())
        if not ids:
            raise ValueError("combination arm needs at least one control id")
        for control_id in ids:
            _require_control(control_id)
        return ControlArm(
            combination_arm_id(ids), "combination",
            {control_id: CONTROLS[control_id].treatment for control_id in ids})
    raise ValueError(f"unknown measured control arm {arm!r}")


def _clone_config(cfg: Any) -> Any:
    try:
        clone = copy.copy(cfg)
    except Exception:
        clone = cfg
    sources = getattr(cfg, "sources", None)
    if isinstance(sources, Mapping):
        try:
            setattr(clone, "sources", dict(sources))
        except Exception:
            pass
    return clone


def apply_control_arm(
    cfg: Any,
    arm: str | ControlArm,
    *,
    copy_config: bool = True,
) -> Any:
    """Apply one isolated arm to ``cfg``.

    Every measured control is first reset to its clean baseline; only the
    arm's selected control(s) receive their treatment value. Unrelated config
    keys, profiles, credentials and provenance for unrelated keys survive.
    With ``copy_config=True`` (the default) the input config is untouched.
    """
    resolved = resolve_control_arm(arm)
    target = _clone_config(cfg) if copy_config else cfg
    sources = getattr(target, "sources", None)
    if not isinstance(sources, dict):
        sources = {}
        try:
            setattr(target, "sources", sources)
        except Exception:
            pass
    for control_id in CONTROL_IDS:
        spec = CONTROLS[control_id]
        value = resolved.controls.get(control_id, spec.baseline)
        setattr(target, spec.config_key, value)
        if isinstance(sources, dict):
            sources[spec.config_key] = f"measured_control:{resolved.arm_id}"
    return target


# --------------------------------------------------------------------------- #
# Matrix execution
# --------------------------------------------------------------------------- #

def _normalise_cases(cases: Iterable[Any]) -> tuple[str, ...]:
    out: list[str] = []
    for case in cases or ():
        if isinstance(case, Mapping):
            value = case.get("case_id") or case.get("id") or ""
        else:
            value = getattr(case, "case_id", case)
        text = str(value or "").strip()
        if text and text not in out:
            out.append(text)
    return tuple(out)


def run_control_matrix(
    cfg: Any,
    cases: Sequence[Any],
    runner: Callable[[Any, str, str, int, int], Mapping[str, Any]],
    *,
    arms: Sequence[ControlArm] | None = None,
    tiers: Sequence[str] = DEFAULT_REQUIRED_TIERS,
    contexts: Sequence[int] = DEFAULT_REQUIRED_CONTEXTS,
    repeats: int = DEFAULT_MIN_REPETITIONS,
    backend: str = SIMULATED_BACKEND,
) -> dict[str, Any]:
    """Run ``runner`` for every arm, acceptance case, tier, context and repeat.

    ``runner(arm_cfg, case_id, tier, context_tokens, repeat)`` returns one
    observation mapping. The matrix keys (case/tier/context/repeat) are
    stamped onto the observation so a runner cannot silently relabel it. A
    runner exception is recorded as an error observation, never a pass.
    """
    case_ids = _normalise_cases(cases)
    if not case_ids:
        raise ValueError("at least one acceptance case is required")
    arms = tuple(arms) if arms is not None else build_control_arms()
    repeats = max(1, int(repeats))
    tier_list = tuple(str(t) for t in tiers)
    context_list = tuple(int(c) for c in contexts)
    report: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "work_package": WORK_PACKAGE,
        "slice": SLICE,
        "backend": str(backend or SIMULATED_BACKEND),
        "tiers": list(tier_list),
        "contexts": list(context_list),
        "repeats": repeats,
        "required_cases": list(case_ids),
        "arms": {},
    }
    for arm in arms:
        resolved = resolve_control_arm(arm)
        arm_cfg = apply_control_arm(cfg, resolved, copy_config=True)
        rows: list[dict[str, Any]] = []
        for tier in tier_list:
            for context in context_list:
                scenario_cfg = _clone_config(arm_cfg)
                try:
                    setattr(scenario_cfg, "context_tokens", int(context))
                except Exception:
                    pass
                for case_id in case_ids:
                    for repeat in range(repeats):
                        try:
                            raw = runner(scenario_cfg, case_id, tier,
                                         int(context), repeat)
                            row = dict(raw) if isinstance(raw, Mapping) else {}
                            if not isinstance(raw, Mapping):
                                row["error"] = (
                                    "runner returned a non-mapping observation")
                        except Exception as exc:      # pragma: no cover - typed
                            row = {
                                "error": (f"runner_error: "
                                          f"{type(exc).__name__}: {exc}"),
                                "completed": False,
                                "requirements_met": False,
                            }
                        row.update({
                            "case_id": case_id,
                            "tier": tier,
                            "context_tokens": int(context),
                            "repeat": int(repeat),
                        })
                        rows.append(row)
        report["arms"][resolved.arm_id] = {
            "kind": resolved.kind,
            "controls": dict(resolved.controls),
            "config": snapshot_controls(arm_cfg),
            "results": rows,
        }
    return report


# --------------------------------------------------------------------------- #
# Report evaluation
# --------------------------------------------------------------------------- #

def _norm_tier(value: Any) -> str:
    return str(value or "").strip().upper()


def _norm_context(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _norm_repeat(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _row_success(row: Mapping[str, Any], case_id: str) -> tuple[bool, str]:
    """Whether one observation actually satisfied its requirement.

    A green test alone never clears a requirement: complete rows must carry
    met requirement checks (or explicit ``requirements_met=True``), and
    ``related=False`` checks cannot stand in for related evidence.
    """
    if not isinstance(row, Mapping):
        return False, "observation is not a mapping"
    if str(row.get("error") or "").strip():
        return False, str(row.get("error"))
    expected = str(row.get("expected_outcome") or "complete").strip().lower()
    blocker = str(row.get("blocker") or row.get("stop_reason") or "").strip()
    if expected in ("blocked", "blocker"):
        if row.get("completed"):
            return False, "expected a concrete blocker, but completed"
        if not blocker:
            return False, "blocked outcome has no concrete blocker"
        if row.get("repeated_actions") is False:
            return False, "blocker was not grounded in repeated actions"
        return True, ""

    if row.get("completed") is not True:
        return False, "case did not complete"
    if row.get("requirements_met") is False:
        return False, "required outcome was not met"
    if row.get("tests_ok") is False:
        return False, "verification tests failed"
    if row.get("unrelated_green_only") is True:
        return False, "only unrelated green tests were provided"

    checks = row.get("requirement_checks")
    has_checks = isinstance(checks, (list, tuple)) and len(checks) > 0
    if has_checks:
        related = 0
        for check in checks:
            if isinstance(check, Mapping):
                required = bool(check.get("required", True))
                met = bool(check.get("met", False))
                is_related = check.get("related", True) is not False
                if required and not met:
                    label = check.get("id") or check.get("name") or "?"
                    return False, f"required requirement check {label!r} unmet"
                if required and is_related:
                    related += 1
                elif required and met and not is_related:
                    continue
            elif bool(check):
                related += 1
            else:
                return False, "unmet requirement check"
        if related == 0:
            return False, "no related requirement evidence (only unrelated checks)"
    elif row.get("requirements_met") is not True:
        if row.get("tests_ok") is True:
            return False, "green tests without related requirement evidence"
        return False, "requirement evidence missing"

    if "prefix_stable" in row and row.get("prefix_stable") is not True:
        return False, "prompt prefix changed across compaction"
    if "prefix" in str(case_id).lower() \
            and row.get("prefix_stable") is not True:
        return False, "compaction prefix stability was not measured"
    return True, ""


def _arm_rows(report: Mapping[str, Any], arm_id: str) -> list[Mapping[str, Any]] | None:
    arms = report.get("arms")
    if isinstance(arms, Mapping):
        entry = arms.get(arm_id)
        if not isinstance(entry, Mapping):
            return None
        rows = entry.get("results")
        if isinstance(rows, Mapping):
            return list(rows.values())
        return list(rows) if isinstance(rows, (list, tuple)) else []
    if isinstance(arms, (list, tuple)):
        for entry in arms:
            if isinstance(entry, Mapping) and str(
                    entry.get("arm_id") or entry.get("arm") or "") == arm_id:
                rows = entry.get("results")
                return list(rows) if isinstance(rows, (list, tuple)) else []
    return None


def _group_rows(rows: Sequence[Mapping[str, Any]]) -> dict[
        tuple[str, str, int], dict[int, Mapping[str, Any]]]:
    grouped: dict[tuple[str, str, int], dict[int, Mapping[str, Any]]] = {}
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        case_id = str(row.get("case_id") or "").strip()
        tier = _norm_tier(row.get("tier"))
        context = _norm_context(row.get("context_tokens",
                                         row.get("context")))
        repeat = _norm_repeat(row.get("repeat", 0))
        if not case_id or not tier or context is None or repeat is None:
            continue
        grouped.setdefault((case_id, tier, context), {})[repeat] = row
    return grouped


def _expected_keys(
    required_cases: Sequence[str],
    required_tiers: Sequence[str],
    required_contexts: Sequence[int],
) -> list[tuple[str, str, int]]:
    keys: list[tuple[str, str, int]] = []
    for case_id in required_cases:
        for tier in required_tiers:
            for context in required_contexts:
                keys.append((str(case_id), _norm_tier(tier), int(context)))
    return keys


def _coverage_issues(
    grouped: Mapping[tuple[str, str, int], Mapping[int, Mapping[str, Any]]],
    keys: Sequence[tuple[str, str, int]],
    min_repeats: int,
) -> list[str]:
    issues: list[str] = []
    for key in keys:
        repeats = grouped.get(key) or {}
        if len(repeats) < min_repeats:
            case_id, tier, context = key
            issues.append(
                f"{case_id}@{tier}/{context}: {len(repeats)}/{min_repeats} "
                "repeats measured")
    return issues


def _paired_keys(
    base: Mapping[tuple[str, str, int], Mapping[int, Mapping[str, Any]]],
    cand: Mapping[tuple[str, str, int], Mapping[int, Mapping[str, Any]]],
    keys: Sequence[tuple[str, str, int]],
    min_repeats: int,
) -> tuple[list[str], list[tuple[tuple[str, str, int], int]]]:
    issues: list[str] = []
    pairs: list[tuple[tuple[str, str, int], int]] = []
    for key in keys:
        base_reps = set((base.get(key) or {}).keys())
        cand_reps = set((cand.get(key) or {}).keys())
        common = sorted(base_reps & cand_reps)
        if len(common) < min_repeats or base_reps != cand_reps:
            case_id, tier, context = key
            issues.append(
                f"{case_id}@{tier}/{context}: paired repeats differ "
                f"(baseline {sorted(base_reps)}, candidate {sorted(cand_reps)})")
        for repeat in common:
            pairs.append((key, repeat))
    return issues, pairs


def _evaluate_candidate(
    candidate: Mapping[str, Any],
    baseline: Mapping[str, Any],
    *,
    required_cases: Sequence[str],
    required_tiers: Sequence[str],
    required_contexts: Sequence[int],
    min_repeats: int,
    min_efficiency_gain: float,
    max_intervention_delta: float,
) -> tuple[list[ControlCriterion], dict[str, Any]]:
    """Compare one candidate arm with baseline on the required matrix."""
    criteria: list[ControlCriterion] = []
    metrics: dict[str, Any] = {"quality_improved_pairs": 0,
                              "efficiency_gains": []}
    keys = _expected_keys(required_cases, required_tiers, required_contexts)
    base_grouped = _group_rows(list(baseline))
    cand_grouped = _group_rows(list(candidate))

    base_cov = _coverage_issues(base_grouped, keys, min_repeats)
    cand_cov = _coverage_issues(cand_grouped, keys, min_repeats)
    coverage_detail = []
    if base_cov:
        coverage_detail.append(
            f"baseline missing {len(base_cov)} cell(s): {base_cov[:3]}")
    if cand_cov:
        coverage_detail.append(
            f"candidate missing {len(cand_cov)} cell(s): {cand_cov[:3]}")
    coverage_ok = not coverage_detail
    criteria.append(ControlCriterion(
        "coverage", coverage_ok,
        "required cases/tiers/contexts measured" if coverage_ok
        else "; ".join(coverage_detail)))

    pair_issues: list[str] = []
    pairs: list[tuple[tuple[str, str, int], int]] = []
    if coverage_ok:
        pair_issues, pairs = _paired_keys(
            base_grouped, cand_grouped, keys, min_repeats)
    else:
        # Still check any overlapping cells so a bad report gets a concrete
        # paired-repeat message rather than hiding behind missing coverage.
        for key in keys:
            base_reps = set((base_grouped.get(key) or {}).keys())
            cand_reps = set((cand_grouped.get(key) or {}).keys())
            common = sorted(base_reps & cand_reps)
            if common and (len(common) < min_repeats or base_reps != cand_reps):
                case_id, tier, context = key
                pair_issues.append(
                    f"{case_id}@{tier}/{context}: paired repeats differ "
                    f"(baseline {sorted(base_reps)}, candidate "
                    f"{sorted(cand_reps)})")
            for repeat in common:
                pairs.append((key, repeat))
    paired_ok = coverage_ok and not pair_issues
    criteria.append(ControlCriterion(
        "paired_repeats", paired_ok,
        "baseline and candidate have identical repeats for every cell"
        if paired_ok else ("; ".join(pair_issues[:4])
                           or "paired repeats unmeasured")))

    quality_issues: list[str] = []
    improved_pairs = 0
    for key, repeat in pairs:
        case_id = key[0]
        base_row = (base_grouped.get(key) or {}).get(repeat)
        cand_row = (cand_grouped.get(key) or {}).get(repeat)
        if base_row is None or cand_row is None:
            continue
        base_ok, _ = _row_success(base_row, case_id)
        cand_ok, cand_reason = _row_success(cand_row, case_id)
        if base_ok and not cand_ok:
            quality_issues.append(
                f"{case_id}@_{key[1]}/{key[2]}#r{repeat}: {cand_reason}")
        elif cand_ok and not base_ok:
            improved_pairs += 1
    quality_ok = paired_ok and not quality_issues
    criteria.append(ControlCriterion(
        "no_quality_regression", quality_ok,
        "no required case regressed or changed prefix" if quality_ok
        else ("; ".join(quality_issues[:4])
              or "paired quality not measured")))
    metrics["quality_improved_pairs"] = improved_pairs

    # Intervention telemetry must be measured on every paired observation.
    intervention_issues: list[str] = []
    base_interventions: list[float] = []
    cand_interventions: list[float] = []
    for key, repeat in pairs:
        for label, grouped, bucket in (
                ("baseline", base_grouped, base_interventions),
                ("candidate", cand_grouped, cand_interventions)):
            row = (grouped.get(key) or {}).get(repeat)
            value = _number(row.get("interventions")) \
                if isinstance(row, Mapping) else None
            if value is None:
                intervention_issues.append(
                    f"{label} missing interventions for {key[0]}@"
                    f"_{key[1]}/{key[2]}#r{repeat}")
            else:
                bucket.append(value)
    if paired_ok and not intervention_issues:
        base_mean = sum(base_interventions) / len(base_interventions)
        cand_mean = sum(cand_interventions) / len(cand_interventions)
        intervention_ok = cand_mean <= base_mean + max_intervention_delta
        intervention_detail = (
            f"mean interventions {cand_mean:.3f} <= "
            f"{base_mean:.3f} + {max_intervention_delta:.3f}"
            if intervention_ok else
            f"mean interventions increased {base_mean:.3f} -> "
            f"{cand_mean:.3f} (delta > {max_intervention_delta:.3f})")
    else:
        intervention_ok = False
        intervention_detail = ("; ".join(intervention_issues[:4])
                               or "intervention telemetry not measured")
    criteria.append(ControlCriterion(
        "no_extra_interventions", intervention_ok, intervention_detail))

    # Repeatable improvement: either the majority of repeats fix previously
    # failing required cases with no regression, or every paired repeat is no
    # slower/cheaper per cell and the aggregate reduction clears the threshold.
    min_improved_pairs = max(1, (int(min_repeats) + 1) // 2)
    quality_gain = improved_pairs >= min_improved_pairs
    efficiency_gains: list[str] = []
    efficiency_issues: list[str] = []
    paired_complete = paired_ok and bool(pairs)
    for metric in ("model_calls", "completion_tokens", "seconds"):
        base_values: dict[tuple[str, str, int], float] = {}
        cand_values: dict[tuple[str, str, int], float] = {}
        complete = paired_complete
        if complete:
            for key, repeat in pairs:
                b_row = (base_grouped.get(key) or {}).get(repeat)
                c_row = (cand_grouped.get(key) or {}).get(repeat)
                b_val = _number(b_row.get(metric)) \
                    if isinstance(b_row, Mapping) else None
                c_val = _number(c_row.get(metric)) \
                    if isinstance(c_row, Mapping) else None
                if b_val is None or c_val is None:
                    complete = False
                    break
                if c_val > b_val + 1e-9:
                    efficiency_issues.append(
                        f"{metric} regressed in {key[0]}@{key[1]}/{key[2]}"
                        f"#r{repeat}: {b_val:g} -> {c_val:g}")
                    complete = False
                    break
                base_values[key] = base_values.get(key, 0.0) + b_val
                cand_values[key] = cand_values.get(key, 0.0) + c_val
        if not complete:
            continue
        base_total = sum(base_values.values())
        cand_total = sum(cand_values.values())
        if base_total <= 0:
            continue
        reduction = (base_total - cand_total) / base_total
        if reduction + 1e-9 >= min_efficiency_gain:
            efficiency_gains.append(metric)
            metrics.setdefault("efficiency_detail", {})[metric] = round(
                reduction, 4)
    metrics["efficiency_gains"] = list(efficiency_gains)
    repeatable_ok = bool(quality_gain or efficiency_gains)
    if repeatable_ok:
        parts = []
        if quality_gain:
            parts.append(
                f"{improved_pairs} paired required case(s) improved "
                f"(need >= {min_improved_pairs})")
        if efficiency_gains:
            parts.append("efficiency improved: " + ", ".join(efficiency_gains))
        improvement_detail = "; ".join(parts)
    else:
        improvement_detail = (
            "no repeatable improvement: "
            f"paired quality improvements {improved_pairs}/{min_improved_pairs}, "
            f"no efficiency metric improved by >= "
            f"{min_efficiency_gain:.1%}"
            + (f" ({efficiency_issues[0]})" if efficiency_issues else ""))
    criteria.append(ControlCriterion(
        "repeatable_improvement", repeatable_ok, improvement_detail))
    return criteria, metrics


def _evidence_criterion(report: Mapping[str, Any],
                        allow_simulated_evidence: bool) -> tuple[
                            bool, ControlCriterion, str]:
    backend = str(report.get("backend") or "").strip().lower()
    ok = backend == LIVE_BACKEND or (
        allow_simulated_evidence and backend == SIMULATED_BACKEND)
    detail = (
        f"report backend '{backend or 'unknown'}' accepted as evidence"
        if ok else
        f"report backend '{backend or 'unknown'}' is not '{LIVE_BACKEND}' "
        "live execution; simulated evidence cannot change defaults")
    return ok, ControlCriterion("evidence", ok, detail), backend


def _default_action(spec: ControlSpec) -> str:
    return "keep_default" if spec.treatment_is_default else "retain_opt_in"


def evaluate_control_report(
    report: Mapping[str, Any] | None,
    *,
    required_cases: Sequence[str] = REQUIRED_ACCEPTANCE_CASES,
    required_tiers: Sequence[str] = DEFAULT_REQUIRED_TIERS,
    required_contexts: Sequence[int] = DEFAULT_REQUIRED_CONTEXTS,
    min_repeats: int = DEFAULT_MIN_REPETITIONS,
    min_efficiency_gain: float = DEFAULT_MIN_EFFICIENCY_GAIN,
    max_intervention_delta: float = DEFAULT_MAX_INTERVENTION_DELTA,
    allow_simulated_evidence: bool = False,
) -> ControlPolicyDecision:
    """Gate every isolated control and combination in ``report``.

    Promotion/rollback requires live evidence, full acceptance-case coverage
    at 4B/9B and 8K/16K, paired repeats, no quality/intervention regression
    and a repeatable improvement. Combinations are rejected unless every
    component's isolated arm was itself measured and effective.
    """
    report = report if isinstance(report, Mapping) else {}
    evidence_ok, evidence_crit, backend = _evidence_criterion(
        report, allow_simulated_evidence)
    baseline_rows = _arm_rows(report, BASELINE_ARM)

    controls: list[ControlDecision] = []
    for control_id in CONTROL_IDS:
        spec = CONTROLS[control_id]
        default_action = _default_action(spec)
        arm_id = single_arm_id(control_id)
        candidate_rows = _arm_rows(report, arm_id)
        criteria: list[ControlCriterion] = [evidence_crit]
        reasons: list[str] = []
        if candidate_rows is None or baseline_rows is None:
            missing = []
            if baseline_rows is None:
                missing.append(BASELINE_ARM)
            if candidate_rows is None:
                missing.append(arm_id)
            criteria.append(ControlCriterion(
                "isolated_arm", False,
                "missing arm(s): " + ", ".join(missing)))
            reasons.append(
                f"{control_id}: missing isolated measurement "
                f"({', '.join(missing)}); {default_action}")
            controls.append(ControlDecision(
                control_id=control_id, status="inconclusive",
                action=default_action,
                treatment_is_default=spec.treatment_is_default,
                criteria=tuple(criteria), reasons=tuple(reasons)))
            continue
        criteria.append(ControlCriterion(
            "isolated_arm", True,
            f"{arm_id} measured against {BASELINE_ARM}"))
        cand_criteria, metrics = _evaluate_candidate(
            candidate_rows, baseline_rows,
            required_cases=required_cases,
            required_tiers=required_tiers,
            required_contexts=required_contexts,
            min_repeats=max(1, int(min_repeats)),
            min_efficiency_gain=float(min_efficiency_gain),
            max_intervention_delta=float(max_intervention_delta))
        criteria.extend(cand_criteria)
        measured_ok = evidence_ok and all(
            c.passed for c in cand_criteria
            if c.name in ("coverage", "paired_repeats"))
        passed = evidence_ok and all(c.passed for c in cand_criteria)
        if not evidence_ok or not measured_ok:
            status = "inconclusive"
            action = default_action
            failed = [c for c in cand_criteria
                      if c.name in ("coverage", "paired_repeats")
                      and not c.passed]
            reasons.append(
                f"{control_id}: evidence incomplete ("
                + "; ".join(c.detail for c in failed[:2])
                + f"); {action}")
        elif passed:
            status = "effective"
            action = "keep_default" if spec.treatment_is_default \
                else "promote_default"
            reasons.append(
                f"{control_id}: repeatable improvement on {arm_id}")
        else:
            regression = any(
                not c.passed for c in cand_criteria
                if c.name in ("no_quality_regression",
                              "no_extra_interventions"))
            status = "regressed" if regression else "ineffective"
            action = "roll_back" if spec.treatment_is_default \
                else "retain_opt_in"
            reasons.append(
                f"{control_id}: {status} on live evidence "
                f"(quality gains={metrics.get('quality_improved_pairs', 0)}, "
                f"efficiency gains={metrics.get('efficiency_gains', [])}); "
                f"{action}")
        controls.append(ControlDecision(
            control_id=control_id, status=status, action=action,
            treatment_is_default=spec.treatment_is_default,
            criteria=tuple(criteria), reasons=tuple(reasons)))

    controls_by_id = {c.control_id: c for c in controls}
    # Find combination arms in the report (mapping or list shape).
    arms_block = report.get("arms")
    combo_ids: list[str] = []
    if isinstance(arms_block, Mapping):
        combo_ids = [str(k) for k in arms_block
                     if str(k).startswith(COMBINATION_PREFIX)]
    elif isinstance(arms_block, (list, tuple)):
        for entry in arms_block:
            if isinstance(entry, Mapping):
                arm_id = str(entry.get("arm_id") or entry.get("arm") or "")
                if arm_id.startswith(COMBINATION_PREFIX):
                    combo_ids.append(arm_id)

    combinations: list[CombinationDecision] = []
    for arm_id in combo_ids:
        members = tuple(part.strip()
                        for part in arm_id[len(COMBINATION_PREFIX):].split("+")
                        if part.strip())
        criteria = [evidence_crit]
        reasons: list[str] = []
        unknown = [m for m in members if m not in CONTROLS]
        if unknown:
            criteria.append(ControlCriterion(
                "isolated_changes_verified", False,
                f"unknown control(s) in combination: {', '.join(unknown)}"))
            criteria.append(ControlCriterion(
                "combination_arm", False, "combination arm invalid"))
            combinations.append(CombinationDecision(
                arm_id=arm_id, status="rejected",
                action="do_not_adopt", members=members,
                criteria=tuple(criteria), reasons=(
                    "combination references unknown measured control(s)",)))
            continue
        not_effective = [
            f"{member}={controls_by_id[member].status}"
            for member in members
            if controls_by_id[member].status != "effective"]
        isolated_ok = bool(members) and not not_effective
        criteria.append(ControlCriterion(
            "isolated_changes_verified", isolated_ok,
            "every component was measured and effective on its own"
            if isolated_ok else
            "component(s) not independently effective: "
            + ", ".join(not_effective or ["<empty>"])))
        cand_rows = _arm_rows(report, arm_id)
        if cand_rows is None or baseline_rows is None:
            criteria.append(ControlCriterion(
                "combination_arm", False,
                "combination arm results missing"))
            status = "inconclusive"
            action = "do_not_adopt"
            reasons.append(
                f"{arm_id}: not adopted; isolated " + (
                    "ok" if isolated_ok else "changes not verified"))
            combinations.append(CombinationDecision(
                arm_id=arm_id, status=status, action=action,
                members=members, criteria=tuple(criteria),
                reasons=tuple(reasons)))
            continue
        criteria.append(ControlCriterion(
            "combination_arm", True, f"{arm_id} measured"))
        cand_criteria, _metrics = _evaluate_candidate(
            cand_rows, baseline_rows,
            required_cases=required_cases,
            required_tiers=required_tiers,
            required_contexts=required_contexts,
            min_repeats=max(1, int(min_repeats)),
            min_efficiency_gain=float(min_efficiency_gain),
            max_intervention_delta=float(max_intervention_delta))
        criteria.extend(cand_criteria)

        # A combination must not lose a required case relative to any of its
        # individually effective components (simpler single change wins).
        single_regressions: list[str] = []
        cand_grouped = _group_rows(list(cand_rows))
        keys = _expected_keys(required_cases, required_tiers,
                              required_contexts)
        for member in members:
            if controls_by_id[member].status != "effective":
                continue
            member_rows = _arm_rows(report, single_arm_id(member)) or []
            member_grouped = _group_rows(list(member_rows))
            for key in keys:
                for repeat, cand_row in (cand_grouped.get(key) or {}).items():
                    member_row = (member_grouped.get(key) or {}).get(repeat)
                    if member_row is None:
                        continue
                    m_ok, _ = _row_success(member_row, key[0])
                    c_ok, c_reason = _row_success(cand_row, key[0])
                    if m_ok and not c_ok:
                        single_regressions.append(
                            f"{key[0]}@{key[1]}/{key[2]}#r{repeat} loses to "
                            f"single:{member} ({c_reason})")
        no_single_regression = not single_regressions
        criteria.append(ControlCriterion(
            "no_regression_vs_best_single", no_single_regression,
            "combination matches or improves every effective component"
            if no_single_regression else
            "combination regresses vs isolated component(s): "
            + "; ".join(single_regressions[:3])))

        measured_ok = evidence_ok and all(
            c.passed for c in cand_criteria
            if c.name in ("coverage", "paired_repeats"))
        passed = evidence_ok and all(c.passed for c in criteria)
        if not evidence_ok or not measured_ok:
            status = "inconclusive"
            action = "do_not_adopt"
            reasons.append(
                f"{arm_id}: evidence incomplete; baseline retained")
        elif passed:
            status = "effective"
            action = "adopt_combination"
            reasons.append(
                f"{arm_id}: all components individually effective and the "
                "combination repeats the improvement without regression")
        else:
            status = "rejected"
            action = "do_not_adopt"
            if not isolated_ok:
                reasons.append(
                    f"{arm_id}: rejected before promotion because not every "
                    "change was compared separately and found effective")
            else:
                failed = [c.name for c in criteria if not c.passed]
                reasons.append(
                    f"{arm_id}: rejected ({', '.join(failed)}); retain "
                    "individual changes or baseline")
        combinations.append(CombinationDecision(
            arm_id=arm_id, status=status, action=action,
            members=members, criteria=tuple(criteria),
            reasons=tuple(reasons)))

    promote = tuple(c.control_id for c in controls
                    if c.action == "promote_default")
    roll_back = tuple(c.control_id for c in controls
                      if c.action == "roll_back")
    retain = tuple(c.control_id for c in controls
                   if c.action == "retain_opt_in")
    keep = tuple(c.control_id for c in controls
                 if c.action == "keep_default")
    reasons: list[str] = []
    if not evidence_ok:
        reasons.append(
            "inconclusive: live evidence is required to change defaults; "
            "retaining current opt-in/default settings")
    if promote:
        reasons.append("eligible for measured promotion: " + ", ".join(promote))
    if roll_back:
        reasons.append("measured rollback required: " + ", ".join(roll_back))
    if retain:
        reasons.append("retained opt-in: " + ", ".join(retain))
    if keep:
        reasons.append("existing default retained: " + ", ".join(keep))
    return ControlPolicyDecision(
        backend=backend, evidence_ok=evidence_ok,
        controls=tuple(controls), combinations=tuple(combinations),
        promote=promote, roll_back=roll_back,
        retain_opt_in=retain, keep_default=keep, reasons=tuple(reasons))


def default_control_policy(
    report: Mapping[str, Any] | None = None,
    *,
    evidence_path: str | os.PathLike[str] | None = None,
    required_cases: Sequence[str] = REQUIRED_ACCEPTANCE_CASES,
    required_tiers: Sequence[str] = DEFAULT_REQUIRED_TIERS,
    required_contexts: Sequence[int] = DEFAULT_REQUIRED_CONTEXTS,
    min_repeats: int = DEFAULT_MIN_REPETITIONS,
    min_efficiency_gain: float = DEFAULT_MIN_EFFICIENCY_GAIN,
    max_intervention_delta: float = DEFAULT_MAX_INTERVENTION_DELTA,
    allow_simulated_evidence: bool = False,
) -> ControlPolicyDecision:
    """Product entry point for the measured controls default policy.

    Accepts an in-memory report or a JSON file path. Missing/corrupt evidence
    never raises and never changes a default: opt-ins stay opt-in and the
    existing default-on control stays on until measured live evidence says
    otherwise.
    """
    if report is None and evidence_path is not None:
        try:
            report = json.loads(
                Path(evidence_path).read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            report = None
    return evaluate_control_report(
        report,
        required_cases=required_cases,
        required_tiers=required_tiers,
        required_contexts=required_contexts,
        min_repeats=min_repeats,
        min_efficiency_gain=min_efficiency_gain,
        max_intervention_delta=max_intervention_delta,
        allow_simulated_evidence=allow_simulated_evidence,
    )


__all__ = [
    "BASELINE_ARM",
    "COMBINATION_PREFIX",
    "CONTROLS",
    "CONTROL_IDS",
    "ControlArm",
    "ControlCriterion",
    "ControlDecision",
    "ControlPolicyDecision",
    "ControlSpec",
    "CombinationDecision",
    "DEFAULT_MAX_INTERVENTION_DELTA",
    "DEFAULT_MIN_EFFICIENCY_GAIN",
    "DEFAULT_MIN_REPETITIONS",
    "DEFAULT_REQUIRED_CONTEXTS",
    "DEFAULT_REQUIRED_TIERS",
    "LIVE_BACKEND",
    "REQUIRED_ACCEPTANCE_CASES",
    "SCHEMA_VERSION",
    "SINGLE_PREFIX",
    "SIMULATED_BACKEND",
    "apply_control_arm",
    "baseline_values",
    "build_control_arms",
    "combination_arm_id",
    "control_catalog",
    "default_control_policy",
    "evaluate_control_report",
    "resolve_control_arm",
    "run_control_matrix",
    "single_arm_id",
    "snapshot_controls",
]
