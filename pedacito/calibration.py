"""Calibration service: explainable recommendations, opt-in mini coding
trials, reproducible calibration reports.

WP-9317 P1 (slice 17B). Three jobs, all data-only:

- `explain_recommendations` turns `profiles.recommend`'s per-role picks into
  explainable evidence: the rules and thresholds that fired, every candidate
  with its score and speed, and why each candidate was rejected or chosen.
- `mini_coding_trial` runs ONE small coding task against a client and grades
  it (AST-validated pure Python, restricted namespace). It is strictly
  OPT-IN: nothing here runs automatically -- reports, the doctor and the
  profile listing never start a trial; only an explicit caller gets here.
- `calibration_report` folds the card state, the compatibility digests and
  the recommendations into one reproducible report: the same inputs (same
  `now`) produce byte-identical JSON, so a saved report can be diffed.

No UI: rendering is a Phase-4 (slice A) concern. No hosted traffic: the
trial talks to the client it is given, nothing else.
"""

from __future__ import annotations

import json
import time

from . import modelcard, profiles
from .inference_opt import COMPAT_VERSION, compatibility_diagnostics, \
    recommendation_status

REPORT_VERSION = 1

# The roles `profiles.recommend` fills, in report order.
ROLES = ("default_profile", "escalate", "verifier", "planner", "summarizer")

# The trial tasks this service knows. Each is one miniature coding prompt
# graded by a modelcard grader; `cases_total` is the grader's case count.
TRIAL_TASKS = {
    "merge_ranges": {
        "prompt": (
            "Write a pure Python function `merge_ranges(ranges)` that takes "
            "a list of `[start, end]` integer intervals (start <= end) and "
            "returns a sorted list of merged `[start, end]` intervals "
            "combining any overlapping or touching intervals (e.g. `[1, 3]` "
            "and `[3, 5]` merge to `[1, 5]`). Do not use any imports. Reply "
            "with the Python function only, no prose."
        ),
        "grader": "merge_ranges",
        "cases_total": len(modelcard._MERGE_RANGES_CASES),
    },
}

DEFAULT_TRIAL_TASK = "merge_ranges"


# --------------------------------------------- explainable recommendations

def _role_rules(role: str) -> list[dict]:
    """The rules and thresholds behind one role (the B4 rules in
    `profiles`), as data a UI can render."""
    if role == "default_profile":
        return [
            {"rule": "must be a local profile", "threshold": None},
            {"rule": "context that fits", "threshold": profiles._WORKER_MIN_CONTEXT,
             "unit": "tokens"},
            {"rule": "generation speed floor",
             "threshold": profiles._WORKER_MIN_TOK_S, "unit": "tok/s"},
            {"rule": "highest calibrated score wins", "threshold": None},
        ]
    if role in ("escalate", "verifier", "planner"):
        return [
            {"rule": "beats the worker's score by",
             "threshold": profiles._ESCALATE_MIN_GAIN},
            {"rule": "a different architecture family is preferred",
             "threshold": None},
            {"rule": "highest score wins among eligible", "threshold": None},
        ]
    # summarizer
    return [
        {"rule": "minimum calibrated score",
         "threshold": profiles._SUMMARIZER_MIN_FIT},
        {"rule": "fastest measured speed wins", "threshold": None},
    ]


def _score_of(row: dict):
    """The row's ranking score (eval pass rate, else card fit); None when
    the row has neither."""
    return profiles._score(row)


def _candidate_entry(role: str, row: dict, winner: str | None,
                     winner_score, worker_name: str = "") -> dict:
    """One candidate with its evidence and (when it lost) why."""
    name = str(row.get("name") or "")
    score = _score_of(row)
    tok = row.get("tok_per_s")
    ctx = row.get("context_fits")
    local = row.get("tier") != "hosted"
    chosen = bool(winner) and name == winner
    rejected = None
    if role == "default_profile":
        if not local:
            rejected = "hosted profile (the worker must be local)"
        elif score is None:
            rejected = "no calibrated score"
        elif (ctx or 0) < profiles._WORKER_MIN_CONTEXT:
            rejected = f"fits {ctx or 0} < {profiles._WORKER_MIN_CONTEXT} " \
                       "context tokens"
        elif (tok or 0.0) < profiles._WORKER_MIN_TOK_S:
            rejected = f"generates {tok or 0.0} < " \
                       f"{profiles._WORKER_MIN_TOK_S} tok/s"
        elif not chosen and score is not None and winner_score is not None \
                and score < winner_score:
            rejected = "score below the winner's"
    elif role in ("escalate", "verifier", "planner"):
        # The specialist set excludes the worker (the B4 rule), so the
        # evidence says so instead of pretending it lost a score contest.
        if name == winner:
            rejected = None
        elif worker_name and name == worker_name:
            rejected = "is the worker profile"
        elif score is None:
            rejected = "no calibrated score"
        elif winner_score is not None and \
                score + 1e-9 < winner_score + profiles._ESCALATE_MIN_GAIN:
            rejected = f"score {score:.2f} does not beat the worker by " \
                       f"{profiles._ESCALATE_MIN_GAIN}"
        else:
            rejected = "another specialist scored higher"
    else:  # summarizer
        if score is None:
            rejected = "no calibrated score"
        elif score < profiles._SUMMARIZER_MIN_FIT:
            rejected = f"score {score:.2f} < " \
                       f"{profiles._SUMMARIZER_MIN_FIT}"
        elif tok is None:
            rejected = "no measured speed"
    return {"name": name, "score": score, "tok_per_s": tok,
            "context_fits": ctx, "local": local, "chosen": chosen,
            "rejected_because": rejected}


def explain_recommendations(rows, recs=None) -> dict:
    """The per-role recommendations with their evidence (WP-9317 P1 slice
    17B).

    `rows` are the `profiles.list_profiles` records; `recs` defaults to
    `profiles.recommend(rows)`. Each role comes back as:

        {"name": winner or None, "reason": ..., "compat_digest": ...,
         "evidence": {"rules": [...thresholds...],
                      "candidates": [{name, score, tok_per_s, context_fits,
                                      local, chosen, rejected_because}],
                      "winner": name or None}}

    Pure data: the picks come from `profiles.recommend`; this only explains
    them (which rules fired, what every candidate scored, why each lost).
    """
    if not isinstance(recs, dict):
        recs = profiles.recommend(rows)
    rows = [r for r in (rows or []) if isinstance(r, dict)]

    def _winner_of(role: str) -> str:
        rec = recs.get(role)
        return str((rec or {}).get("name") or "") if isinstance(rec, dict) \
            else ""

    def _score_of_name(name: str):
        return next((_score_of(r) for r in rows
                     if str(r.get("name") or "") == name), None)

    worker_name = _winner_of("default_profile")
    out: dict = {}
    for role in ROLES:
        winner = _winner_of(role) or None
        winner_score = _score_of_name(winner) if winner else None
        candidates = [_candidate_entry(role, row, winner, winner_score,
                                       worker_name) for row in rows]
        # The summarizer's "slower than the winner" needs the winner's speed.
        if role == "summarizer" and winner:
            winner_tok = next((r.get("tok_per_s") for r in rows
                               if str(r.get("name") or "") == winner), None)
            for entry in candidates:
                if not entry["chosen"] and entry["rejected_because"] is None \
                        and entry["tok_per_s"] is not None \
                        and winner_tok is not None \
                        and entry["tok_per_s"] < winner_tok:
                    entry["rejected_because"] = \
                        f"slower than the winner ({entry['tok_per_s']} < " \
                        f"{winner_tok} tok/s)"
        rec = recs.get(role)
        rec = rec if isinstance(rec, dict) else {}
        out[role] = {
            "name": winner,
            "reason": str(rec.get("reason") or ""),
            "compat_digest": str(rec.get("compat_digest") or ""),
            "evidence": {"rules": _role_rules(role),
                         "candidates": candidates,
                         "winner": winner},
        }
    return out


# --------------------------------------------- opt-in mini coding trials

def mini_coding_trial(client, *, task: str = DEFAULT_TRIAL_TASK,
                      max_tokens: int = 512) -> dict:
    """One OPT-IN miniature coding trial against `client` (WP-9317 P1 slice
    17B).

    Nothing calls this automatically: `calibration_report`, the doctor and
    the profile listing never start a trial. Only an explicit caller -- a
    user action, a `--trial` flag -- gets here, which is what makes the
    trial opt-in. `client` is the LLM client for the candidate profile (the
    caller builds it; the trial never contacts anything else).

    Sends one small coding task, extracts the Python from the reply,
    AST-validates it (no imports, no dunder access) and grades it in a
    restricted namespace (the same grader `modelcard`'s coding-logic probe
    uses). The result is data-only:

        {"task", "ok", "score", "detail",
         "evidence": {"extracted", "ast_valid", "ast_error",
                      "cases_passed", "cases_total"}}

    A bad reply never raises: an unusable answer comes back `ok=False` with
    the explainable detail, so a trial can never take down a report."""
    name = str(task or "")
    spec = TRIAL_TASKS.get(name)
    if spec is None:
        return {"task": name, "ok": False, "score": 0.0,
                "detail": f"unknown trial task '{name}'",
                "evidence": {"extracted": False, "ast_valid": False,
                             "ast_error": f"no task '{name}'",
                             "cases_passed": 0, "cases_total": 0}}
    total = int(spec.get("cases_total") or 0)
    evidence = {"extracted": False, "ast_valid": False, "ast_error": "",
                "cases_passed": 0, "cases_total": total}
    try:
        reply = client.chat([{"role": "user", "content": spec["prompt"]}],
                            max_tokens)
    except Exception as exc:
        return {"task": name, "ok": False, "score": 0.0,
                "detail": f"trial call failed: {type(exc).__name__}",
                "evidence": evidence}
    code = modelcard._extract_python(reply or "")
    evidence["extracted"] = bool(code.strip())
    tree, err = modelcard._validate_pure_python_ast(code)
    evidence["ast_valid"] = tree is not None
    evidence["ast_error"] = err
    if tree is None:
        return {"task": name, "ok": False, "score": 0.0,
                "detail": err or "no Python code in the reply",
                "evidence": evidence}
    score, detail = modelcard._grade_merge_ranges(code)
    evidence["cases_passed"] = int(round(float(score) * total)) if total \
        else 0
    return {"task": name, "ok": bool(score >= 1.0), "score": float(score),
            "detail": detail or "all merge_ranges cases passed",
            "evidence": evidence}


# --------------------------------------------- reproducible reports

def _card_status(card, now: float) -> tuple[str, float | None]:
    """The card's calibration status against an injected clock (the same
    rule `profiles.list_profiles` applies, but reproducible: the age is
    computed from `now`, never from the wall clock at call time).

    Returns (status, age_days); status is one of `ok`, `stale`,
    `re-calibrate`, `uncalibrated`."""
    if card is None:
        return "uncalibrated", None
    ts = card.get("ts", 0)
    try:
        ts = float(ts or 0)
    except (TypeError, ValueError):
        ts = 0.0
    age = round((now - ts) / 86400, 1) if ts > 0 else None
    if card.get("version") != modelcard.CARD_VERSION:
        return "re-calibrate", age
    if age is None or age > modelcard.CARD_TTL_DAYS:
        return "stale", age
    return "ok", age


def calibration_report(cfg=None, *, rows=None, cards=None, now=None,
                       saved=None, recs=None) -> dict:
    """The reproducible calibration report (WP-9317 P1 slice 17B).

    Pure data: per-profile card state (status, age, compat digest, card
    warnings), the explainable recommendations, and -- when `saved` is a
    compatibility fingerprint captured with an earlier recommendation -- the
    negative-control verdict of `inference_opt.recommendation_status`
    against the current fingerprint of `cfg`. No trial, no network, no
    writes: the same inputs (same `now`) produce the same JSON bytes.

    The card status and age are recomputed from the injected `now` (not the
    wall clock), so the report never carries a call-time value. `rows`/`recs`
    default to `profiles.list_profiles(cfg)` / `profiles.recommend(rows)`;
    `cards` to the model-card store.
    """
    now = time.time() if now is None else float(now)
    if rows is None:
        rows = profiles.list_profiles(cfg) if cfg is not None else []
    rows = [r for r in (rows or []) if isinstance(r, dict)]
    if cards is None:
        cards = modelcard._load_all()
    if recs is None:
        recs = profiles.recommend(rows) if rows else {}

    by_name = {str(r.get("name") or ""): r for r in rows}
    profile_entries: list[dict] = []
    for name in sorted(by_name):
        row = by_name[name]
        model = str(row.get("model") or "")
        server = str(row.get("server") or "")
        key = f"{server.rstrip('/')}|{model}"
        card = cards.get(key) if isinstance(cards, dict) else None
        card = card if isinstance(card, dict) else None
        compat = row.get("compat") if isinstance(row.get("compat"), dict) \
            else {}
        status, age_days = _card_status(card, now)
        profile_entries.append({
            "name": name,
            "model": model,
            "status": status,
            "age_days": age_days,
            "size_bytes": row.get("size_bytes"),
            "compat_digest": str(compat.get("digest") or ""),
            "warnings": list(row.get("warnings") or ()),
        })
    status_counts: dict = {}
    for entry in profile_entries:
        status_counts[entry["status"]] = \
            status_counts.get(entry["status"], 0) + 1
    explained = explain_recommendations(rows, recs)
    report = {
        "version": REPORT_VERSION,
        "now": now,
        "profiles": profile_entries,
        "recommendations": explained,
        "summary": {
            "profiles": len(profile_entries),
            "by_status": status_counts,
            "recommended_roles": sum(1 for role in ROLES
                                     if explained.get(role, {}).get("name")),
            "compat_version": COMPAT_VERSION,
        },
    }
    if saved is not None and cfg is not None:
        current = compatibility_diagnostics(cfg)
        report["recommendation_status"] = recommendation_status(saved,
                                                                current)
    return report


def report_json(report) -> str:
    """The report as deterministic JSON: sorted keys, stable separators.

    Two reports built from the same inputs (same `now`) are byte-identical,
    so a saved report can be diffed across runs (WP-9317 P1 slice 17B).
    """
    return json.dumps(report, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True)