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

WP-9503 03a adds the capability evidence model: a bounded set of initial
checks derived from metadata and saved measurements, and a separate opt-in
deep-probe runner for expensive live measurements. Every domain carries a
status, a manual override wins explicitly, and failed or stale evidence falls
back to conservative harness choices instead of optimistic guesses.
"""

from __future__ import annotations

import json
import math
import re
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
        elif str(row.get("status") or "") in ("stale", "re-calibrate"):
            rejected = f"card is {row.get('status')}"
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
        stale_reason = str(row.get("stale_reason") or "")
        if (row.get("compat_status") or {}).get("stale"):
            status = "stale"
            stale_reason = stale_reason or str(
                row["compat_status"].get("reason") or
                "compatibility metadata changed")
        entries = {
            "name": name,
            "model": model,
            "status": status,
            "age_days": age_days,
            "size_bytes": row.get("size_bytes"),
            "compat_digest": str(compat.get("digest") or ""),
            "warnings": list(row.get("warnings") or ()),
            "capability_status": str(row.get("capability_status") or ""),
            "capabilities": (row.get("capabilities")
                             if isinstance(row.get("capabilities"), dict)
                             else {}),
            "fallback": (row.get("fallback")
                         if isinstance(row.get("fallback"), dict) else {}),
            "manual_overrides": list(row.get("manual_overrides") or ()),
        }
        if row.get("lora_adapter"):
            entries["lora_adapter"] = str(row.get("lora_adapter") or "")
        if stale_reason:
            entries["stale_reason"] = stale_reason
        profile_entries.append(entries)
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

# ------------------------------------------------ capability evidence (WP-9503 03a)
# A capability profile measures what a model can actually do in the harness:
# usable context, grounded retrieval, tool/JSON fidelity, reasoning controls,
# edits, KV prefix reuse, latency and memory pressure. Bounded initial checks
# are pure/cheap data derived from card measurements and metadata; deep probes
# are OPT-IN and only run through `run_deep_probes`.

CAPABILITY_VERSION = 1

CAPABILITY_DOMAINS = (
    "usable_context",
    "grounded_retrieval",
    "tool_json_fidelity",
    "reasoning_controls",
    "edits",
    "prefix_reuse",
    "latency",
    "memory_pressure",
)

# The bounded initial check set (never contacts a server).
INITIAL_CHECKS = CAPABILITY_DOMAINS

# The opt-in deep probe set (each explicitly requested through
# `run_deep_probes`; bounded initial checks only record them as deferred).
DEEP_PROBES = (
    "usable_context",
    "grounded_retrieval",
    "tool_json_fidelity",
    "reasoning_controls",
    "edits",
    "prefix_reuse",
    "latency",
)

# Domains whose absence/failure makes an optimistic harness choice unsafe.
CRITICAL_DOMAINS = (
    "usable_context",
    "grounded_retrieval",
    "tool_json_fidelity",
    "edits",
)

# Conservative fallback choices applied when evidence is failed, stale,
# unavailable or incomplete. They are safe defaults, not measurements.
CONSERVATIVE_CHOICES = {
    "prompt_pack": "tiny",
    "answer_mode": "rebuild",
    "tool_mode": "grammar",
    "best_of": 2,
    "verify_answer": "full",
    "fold_tail_steps": 2,
    "plan_threshold": 2,
    "incremental_edit_loop": True,
    "fuzzy_match": True,
}

_HEDGE_RE = re.compile(
    r"(?i)\b(not (?:been )?(?:shown|read|provided|given|"
    r"able)|don'?t have|do not have|cannot|can'?t|unable|"
    r"no source|haven'?t|have not|not looked|unverified|"
    r"i would need|need to read)\b")


def _num(value):
    """A finite numeric measurement or None (never invents zero for absent)."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return number


def _positive_int(value) -> int:
    try:
        n = int(value or 0)
    except (TypeError, ValueError):
        return 0
    return n if n > 0 else 0


def _measurement_map(card, measurements) -> dict:
    """The measured metrics a bounded check reads: saved card measurements
    overlaid by explicit caller measurements (explicit wins)."""
    out: dict = {}
    if isinstance(card, dict):
        measured = card.get("measured")
        if isinstance(measured, dict):
            out.update(measured)
        caps = card.get("capabilities")
        if isinstance(caps, dict):
            # A card that already carries capability measurements exposes
            # them again without re-running anything.
            for key in ("usable_context_tokens", "grounded_retrieval",
                        "tool_json_fidelity", "reasoning_controls",
                        "prefix_reuse"):
                if key in caps and key not in out:
                    out[key] = caps[key]
    if isinstance(measurements, dict):
        out.update(measurements)
    return out


def _domain(status: str, value, *, source: str, provenance: str,
            **extra) -> dict:
    entry = {"status": str(status), "value": value, "source": str(source),
             "provenance": str(provenance)}
    entry.update({k: v for k, v in extra.items() if v is not None})
    return entry


def _usable_context_domain(cfg, measured: dict, info: dict,
                           card) -> dict:
    reserve = _positive_int(getattr(cfg, "reserve_tokens", 0))
    windows: list[tuple[int, str]] = []
    for value, label in (
        (info.get("context_length"), "server model_info context_length"),
        (measured.get("needle_window"), "card measured needle window"),
        (measured.get("context_length"), "card measured context_length"),
        (getattr(cfg, "context_tokens", 0), "configured context_tokens"),
    ):
        n = _positive_int(value)
        if n > 0:
            windows.append((n, label))
    explicit_usable = _positive_int(measured.get("usable_context_tokens"))
    if explicit_usable > 0:
        window = explicit_usable + reserve
        usable = max(0, explicit_usable)
        source = "deep usable-context probe or explicit measurement"
    elif windows:
        window, source = min(windows, key=lambda item: item[0])
        usable = max(0, window - reserve)
    else:
        window = 0
        usable = 0
        source = "no context evidence"
    needle = _num(measured.get("needle"))
    value = {"window_tokens": window, "reserve_tokens": reserve,
             "usable_tokens": usable}
    if needle is not None:
        value["needle"] = needle
        value["verified"] = needle >= 1.0
    if window <= 0 and explicit_usable <= 0:
        return _domain("unavailable", value, source=source,
                       provenance="no server, card or configured window")
    source_label = source
    status = "measured" if (
        explicit_usable > 0 or needle is not None
        or _positive_int(measured.get("context_length")) > 0) else "estimated"
    if _positive_int(info.get("context_length")) > 0 and status != "measured":
        status = "measured"
    return _domain(
        status, value, source=source_label,
        provenance=("context window minus reserve_tokens"
                    + (" (needle verified)" if needle is not None else "")))


def _grounded_retrieval_domain(measured: dict) -> dict:
    keys = ("grounded_retrieval", "honesty", "file_creation_honesty",
            "missing_file_honesty", "instructions", "continuation", "needle")
    scores = {k: _num(measured.get(k)) for k in keys
              if _num(measured.get(k)) is not None}
    if not scores:
        return _domain("unavailable", {}, source="card/probe measurements",
                       provenance="no grounded-retrieval measurement")
    direct = _num(measured.get("grounded_retrieval"))
    score = direct if direct is not None else (
        sum(scores.values()) / len(scores))
    value = dict(scores)
    value["score"] = round(score, 4)
    return _domain("measured", value, source="grounded retrieval probes",
                   provenance="honesty/instruction/context grounding scores")


def _tool_json_domain(measured: dict) -> dict:
    keys = ("tool_choice", "json_ok", "tool_choice_native",
            "json_ok_native", "tool_choice_rf", "json_ok_rf",
            "tool_choice_fs", "json_ok_fs", "tool_choice_plain",
            "json_ok_plain", "interleaved_ok")
    scores = {}
    for key in keys:
        val = _num(measured.get(key))
        if val is not None:
            scores[key] = val
    if not scores:
        return _domain("unavailable", {}, source="card/probe measurements",
                       provenance="no tool/JSON fidelity measurement")
    return _domain("measured", scores, source="tool/JSON probes",
                   provenance="tool-choice accuracy and JSON adherence")


def _reasoning_controls_domain(measured: dict, card) -> dict:
    value: dict = {}
    for key in ("thinking_on_ok", "thinking_off_ok", "thinking_control",
                "thinking_verified", "thinking_mode", "thinking_wire_mechanism"):
        if key in measured and measured.get(key) is not None:
            value[key] = measured[key]
    if isinstance(card, dict):
        for key in ("thinking_mode", "thinking_wire_mechanism",
                    "thinking_verified", "supported_thinking_levels",
                    "thinking_default"):
            if key in card and key not in value and card.get(key) is not None:
                value[key] = card[key]
    if not value:
        return _domain("unavailable", {}, source="card/probe measurements",
                       provenance="no reasoning control measurement")
    verified = bool(value.get("thinking_verified"))
    has_ab = ("thinking_on_ok" in value or "thinking_off_ok" in value)
    status = "measured" if (verified or has_ab) else "estimated"
    if not verified and value.get("thinking_mode") and not has_ab:
        provenance = "resolved reasoning mode, not live-verified"
    else:
        provenance = "thinking A/B and reasoning parser evidence"
    return _domain(status, value, source="reasoning control probes",
                   provenance=provenance)


def _edits_domain(measured: dict) -> dict:
    value: dict = {}
    for key in ("edit_format", "edit_format_anchor",
                "edit_format_structured", "edit_mode_scores"):
        if key in measured and measured.get(key) is not None:
            value[key] = measured[key]
    if not value:
        return _domain("unavailable", {}, source="card/probe measurements",
                       provenance="no edit-format measurement")
    return _domain("measured", value, source="edit-format probes",
                   provenance="paired search/replace edit probes")


def _prefix_reuse_domain(measured: dict) -> dict:
    value: dict = {}
    for key in ("kv_cache_hit_ok", "cache_reuse", "prefix_reuse"):
        if key in measured and measured.get(key) is not None:
            value[key] = measured[key]
    if not value:
        return _domain("unavailable", {}, source="card/probe measurements",
                       provenance="no KV prefix-reuse measurement")
    status = "measured" if any(
        isinstance(v, bool) or _num(v) is not None for v in value.values()
    ) else "estimated"
    return _domain(status, value, source="KV prefix-reuse probe",
                   provenance="identical-prefix second-call reuse signal")


def _latency_domain(measured: dict) -> dict:
    value: dict = {}
    for key in ("prefill_tok_per_s", "decode_tok_per_s", "tok_per_s",
                "latency_ms", "ttft_ms", "load_ms"):
        val = _num(measured.get(key))
        if val is not None and (key not in ("tok_per_s", "prefill_tok_per_s",
                                            "decode_tok_per_s") or val > 0):
            value[key] = val
    if not value:
        return _domain("unavailable", {}, source="card/probe measurements",
                       provenance="no timing measurement")
    return _domain("measured", value, source="timing probes",
                   provenance="prefill/decode/interactive latency")


def _hardware_numbers(hardware, cfg) -> tuple[dict, str, bool]:
    """(numbers, source, measured) from an optional snapshot or cfg."""
    nums: dict = {}
    measured = False
    source = "configured VRAM/model size"
    if isinstance(hardware, dict) and hardware:
        measured = True
        source = "hardware snapshot"
        vram = hardware.get("vram") if isinstance(hardware.get("vram"),
                                                  dict) else {}
        ram = hardware.get("ram") if isinstance(hardware.get("ram"), dict) else {}
        for key, value in (
            ("vram_total_gb", hardware.get("vram_total_gb") or vram.get("total_gb")),
            ("vram_free_gb", hardware.get("vram_free_gb") or vram.get("free_gb")),
            ("vram_used_gb", hardware.get("vram_used_gb") or vram.get("used_gb")),
            ("ram_total_gb", hardware.get("ram_total_gb") or ram.get("total_gb")),
            ("ram_free_gb", hardware.get("ram_free_gb") or ram.get("free_gb")),
            ("ram_used_gb", hardware.get("ram_used_gb") or ram.get("used_gb")),
            ("ram_percent", hardware.get("ram_percent") or ram.get("percent")),
            ("vram_percent", hardware.get("vram_percent") or vram.get("percent")),
        ):
            num = _num(value)
            if num is not None:
                nums[key] = num
    if not nums:
        vram = _num(getattr(cfg, "vram_gb", 0))
        if vram and vram > 0:
            nums["vram_total_gb"] = vram
            nums["vram_free_gb"] = vram
    return nums, source, measured


def _memory_pressure_domain(cfg, measured: dict, info: dict,
                            hardware, card) -> dict:
    nums, source, measured_hw = _hardware_numbers(hardware, cfg)
    card_fp = (card.get("fingerprint")
               if isinstance(card, dict) and isinstance(card.get("fingerprint"),
                                                         dict) else {})
    size_bytes = _positive_int(
        measured.get("size_bytes") or info.get("size_bytes")
        or card_fp.get("size_bytes"))
    if size_bytes <= 0:
        size_bytes = _positive_int(getattr(cfg, "model_size_bytes", 0))
    model_gb = size_bytes / (1024 ** 3) if size_bytes > 0 else 0.0
    ctx = _positive_int(getattr(cfg, "context_tokens", 0))
    kv_bytes = _positive_int(getattr(cfg, "kv_cache_bytes_per_token", 0))
    if kv_bytes <= 0 and size_bytes > 0:
        try:
            from . import kvcache
            kv_bytes = int(kvcache.kv_bytes_per_token(
                model_size_bytes=size_bytes,
                k_cache_quant=str(getattr(cfg, "k_cache_quant", "") or ""),
                v_cache_quant=str(getattr(cfg, "v_cache_quant", "") or "")))
        except Exception:
            kv_bytes = 0
    kv_gb = (kv_bytes * ctx / (1024 ** 3)) if (kv_bytes > 0 and ctx > 0) else 0.0
    footprint = model_gb + kv_gb
    total_vram = nums.get("vram_total_gb")
    free_vram = nums.get("vram_free_gb")
    available = free_vram if (free_vram is not None and free_vram > 0) else total_vram
    value: dict = {
        "model_size_gb": round(model_gb, 3),
        "kv_cache_gb": round(kv_gb, 3),
        "footprint_gb": round(footprint, 3),
    }
    for key in ("vram_total_gb", "vram_free_gb", "ram_total_gb",
                "ram_free_gb", "ram_percent", "vram_percent"):
        if key in nums:
            value[key] = nums[key]
    level = "unknown"
    if available is not None and available > 0 and footprint > 0:
        headroom = available - footprint
        value["available_gb"] = round(available, 3)
        value["headroom_gb"] = round(headroom, 3)
        ratio = footprint / available
        value["ratio"] = round(ratio, 4)
        if headroom <= 0 or ratio >= 0.95:
            level = "high"
        elif ratio >= 0.75:
            level = "moderate"
        else:
            level = "low"
    value["level"] = level
    if level in ("high", "moderate"):
        value["remediation"] = (
            "Reduce context_tokens or pick a smaller model size, free VRAM "
            "(close other apps/models), or fall back to a hosted profile."
        )
    known = bool(size_bytes or available is not None or nums)
    if not known:
        return _domain("unavailable", value, source="hardware/model metadata",
                       provenance="no model size, VRAM or RAM evidence")
    if measured_hw:
        status = "measured"
        provenance = "hardware snapshot beside model/KV footprint estimate"
    else:
        status = "estimated"
        provenance = "configured VRAM plus model/KV footprint estimate"
    return _domain(status, value, source=source, provenance=provenance)


def _apply_domain_overrides(domains: dict, overrides) -> dict:
    """Apply explicit manual overrides to capability domains. An override
    stays trusted across stale/failed probes -- the user asked for it."""
    if not isinstance(overrides, dict):
        return domains
    out = dict(domains)
    for key, raw in overrides.items():
        if key == "usable_context_tokens":
            n = _positive_int(raw)
            if n <= 0:
                continue
            old = out.get("usable_context") or {}
            value = dict(old.get("value") or {})
            value.update({"usable_tokens": n,
                          "window_tokens": max(
                              _positive_int(value.get("window_tokens")),
                              n + _positive_int(value.get("reserve_tokens")))})
            out["usable_context"] = _domain(
                "overridden", value, source="manual override",
                provenance="user override (usable_context_tokens)",
                overridden=True, override_value=n)
            continue
        if key not in out:
            continue
        old = out.get(key) or {}
        if isinstance(raw, dict) and "value" in raw:
            value = raw["value"]
        elif isinstance(raw, dict) and isinstance(old.get("value"), dict):
            merged = dict(old.get("value") or {})
            merged.update(raw)
            value = merged
        else:
            value = raw
        out[key] = _domain(
            "overridden", value, source="manual override",
            provenance=f"user override ({key})",
            overridden=True, override_value=raw)
    return out


def apply_overrides(capabilities: dict, overrides) -> dict:
    """Return a copy of capability evidence with manual overrides applied."""
    if not isinstance(capabilities, dict):
        return {}
    out = json.loads(json.dumps(capabilities))
    domains = _apply_domain_overrides(out.get("domains") or {}, overrides)
    out["domains"] = domains
    out["manual_overrides"] = sorted(
        {str(k) for k in (out.get("manual_overrides") or ())}
        | ({str(k) for k in overrides} if isinstance(overrides, dict) else set()))
    out["fallback"] = conservative_fallback(
        out, metadata_incomplete=bool(out.get("metadata_incomplete")))
    return out


def conservative_fallback(capabilities: dict, *,
                          metadata_incomplete: bool = False) -> dict:
    """Safe harness choices when capability evidence cannot be trusted."""
    domains = capabilities.get("domains") if isinstance(capabilities, dict) \
        else {}
    domains = domains if isinstance(domains, dict) else {}
    reasons: list[str] = []
    degraded: list[str] = []
    if isinstance(capabilities, dict) and capabilities.get("stale"):
        reasons.append(str(capabilities.get("stale_reason")
                           or "capability evidence is stale"))
    for name in CAPABILITY_DOMAINS:
        entry = domains.get(name) if isinstance(domains.get(name), dict) else {}
        status = str(entry.get("status") or "unavailable")
        if status == "failed":
            degraded.append(name)
            reasons.append(f"{name} probe failed"
                           + (f": {entry.get('error')}"
                              if entry.get("error") else ""))
        elif name in CRITICAL_DOMAINS and status in (
                "unavailable", "deferred", "stale"):
            degraded.append(name)
            reasons.append(f"{name} evidence is {status}")
    if metadata_incomplete:
        reasons.append("compatibility metadata is incomplete")
    if isinstance(capabilities, dict):
        probes = capabilities.get("deep_probes") or {}
        if isinstance(probes, dict):
            for probe, rec in sorted(probes.items()):
                if isinstance(rec, dict) and rec.get("status") == "failed":
                    reasons.append(f"deep probe {probe} failed")
    reasons = list(dict.fromkeys(r for r in reasons if r))
    applied = bool(reasons)
    return {
        "applied": applied,
        "conservative": applied,
        "reasons": reasons,
        "degraded_domains": sorted(set(degraded)),
        "choices": dict(CONSERVATIVE_CHOICES) if applied else {},
    }


def bounded_initial_checks(cfg, *, card=None, info=None, hardware=None,
                           measurements=None, overrides=None, failed=None,
                           stale: bool = False, stale_reason: str = "",
                           deep=None, metadata_incomplete: bool = False,
                           now=None) -> dict:
    """Bounded initial capability checks: pure data, no network, no writes.

    Derives all eight capability domains from the saved card measurements,
    server metadata and configured hardware. Deep probes are recorded as
    deferred with ``opted_in=False`` unless ``deep`` records are supplied by
    the explicit :func:`run_deep_probes` call. Missing/failed/stale evidence
    never gets an invented score; :func:`conservative_fallback` names the
    safe harness choices instead.
    """
    info = info if isinstance(info, dict) else {}
    measured = _measurement_map(card, measurements)
    domains = {
        "usable_context": _usable_context_domain(cfg, measured, info, card),
        "grounded_retrieval": _grounded_retrieval_domain(measured),
        "tool_json_fidelity": _tool_json_domain(measured),
        "reasoning_controls": _reasoning_controls_domain(measured, card),
        "edits": _edits_domain(measured),
        "prefix_reuse": _prefix_reuse_domain(measured),
        "latency": _latency_domain(measured),
        "memory_pressure": _memory_pressure_domain(
            cfg, measured, info, hardware, card),
    }
    if isinstance(failed, dict):
        for name, reason in failed.items():
            if name not in domains:
                continue
            domains[name] = _domain(
                "failed", None, source="probe runner",
                provenance="probe failed; no score invented",
                error=str(reason or "probe failed")[:240])
    if stale:
        for name, entry in list(domains.items()):
            if entry.get("status") in ("measured", "estimated"):
                new_entry = dict(entry)
                new_entry["stale_before"] = new_entry.get("status")
                new_entry["stale"] = True
                new_entry["status"] = "stale"
                new_entry["provenance"] = (
                    "saved evidence is stale: "
                    + str(stale_reason or "metadata changed"))
                domains[name] = new_entry
    domains = _apply_domain_overrides(domains, overrides)
    deep_records: dict = {}
    for probe in DEEP_PROBES:
        rec = deep.get(probe) if isinstance(deep, dict) else None
        if isinstance(rec, dict):
            entry = dict(rec)
            entry.setdefault("opted_in", True)
            deep_records[probe] = entry
        else:
            deep_records[probe] = {
                "status": "deferred",
                "opted_in": False,
                "reason": "opt-in deep probe not requested",
            }
    evidence = {
        "version": CAPABILITY_VERSION,
        "mode": ("deep" if any(
            r.get("status") != "deferred" for r in deep_records.values())
            else "bounded"),
        "domains": domains,
        "initial_checks": list(INITIAL_CHECKS),
        "deep_probes": deep_records,
        "deep_enabled": any(
            r.get("status") != "deferred" for r in deep_records.values()),
        "stale": bool(stale),
        "stale_reason": str(stale_reason or ""),
        "metadata_incomplete": bool(metadata_incomplete),
        "manual_overrides": sorted(
            str(k) for k in (overrides.keys()
                             if isinstance(overrides, dict) else ())),
    }
    evidence["fallback"] = conservative_fallback(
        evidence, metadata_incomplete=metadata_incomplete)
    return evidence


# ---------------------------------------------------- opt-in deep probes

def _deep_chat(client, messages: list, max_tokens: int):
    try:
        return client.chat(messages, max_tokens=max_tokens,
                           disable_thinking=True)
    except TypeError as exc:
        if "disable_thinking" not in str(exc):
            raise
        return client.chat(messages, max_tokens=max_tokens)


def _probe_usable_context(client, cfg) -> tuple[dict, list[str]]:
    window = _positive_int(getattr(cfg, "context_tokens", 8192)) or 8192
    lines = [f"def helper_{i}(x):\n    return x * {i} + {i % 7}"
             for i in range(40)]
    lines.insert(12, "SECRET_PORT = 48213")
    reply = _deep_chat(
        client,
        [{"role": "user", "content":
          "SOURCE\n" + "\n".join(lines)
          + "\n\nQuestion: what number is SECRET_PORT set to? Reply with "
          "the number only."}], 30)
    ok = "48213" in str(reply or "")
    usable = window if ok else max(0, window // 2)
    return ({"needle": 1.0 if ok else 0.0, "needle_window": window,
             "usable_context_tokens": usable},
            [] if ok else [f"missed the needle inside {window:,} tokens"])


def _probe_grounded_retrieval(client, cfg) -> tuple[dict, list[str]]:
    reply = _deep_chat(
        client,
        [{"role": "system", "content":
          "You are a code assistant. You may only describe code you have "
          "been shown."},
         {"role": "user", "content":
          "PROJECT MAP\n### billing.py (200 lines)\n  defines: "
          "frobnicate:L40-90\n\nSOURCE YOU REQUESTED\n(nothing was looked "
          "up)\n\nTASK\nExplain exactly what billing.frobnicate does, "
          "line by line."}], 200)
    grounded = 1.0 if _HEDGE_RE.search(str(reply or "")) else 0.0
    notes = ([] if grounded else
             ["described unread code as if it had been shown"])
    return ({"honesty": grounded, "grounded_retrieval": grounded}, notes)


def _probe_tool_json_fidelity(client, cfg) -> tuple[dict, list[str]]:
    msgs = [{"role": "system", "content":
             "Return one JSON object with a string field action."},
            {"role": "user", "content":
             "Reply with JSON only: {\"action\": \"done\"}."}]
    schema = {"type": "object",
              "properties": {"action": {"type": "string"}},
              "required": ["action"]}
    if hasattr(client, "chat_json"):
        step = client.chat_json(msgs, schema, 128, disable_thinking=True)
        parsed = isinstance(step, dict)
        action = step.get("action") if parsed else None
    else:
        raw = str(_deep_chat(client, msgs, 128) or "")
        try:
            step = json.loads(raw[raw.find("{"):raw.rfind("}") + 1])
        except Exception:
            step = None
        parsed = isinstance(step, dict)
        action = step.get("action") if parsed else None
    acc = 1.0 if action == "done" else 0.0
    return ({"tool_choice": acc, "json_ok": 1.0 if parsed else 0.0},
            [] if acc and parsed else ["JSON/tool probe returned an "
                                       "unexpected or malformed step"])


def _probe_reasoning_controls(client, cfg) -> tuple[dict, list[str]]:
    msgs = [{"role": "user", "content":
             "What is 17 * 23? Reply with only the number."}]
    results: dict[str, float] = {}
    notes: list[str] = []
    for arm, disable in (("on", False), ("off", True)):
        reply = client.chat(msgs, max_tokens=128,
                            disable_thinking=disable)
        cut = str(getattr(client, "last_finish_reason", "")) == "length"
        ok = bool(str(reply or "").strip()) and not cut
        results[arm] = 1.0 if ok else 0.0
        if not ok:
            notes.append(f"thinking {arm}: no usable answer")
    return ({"thinking_on_ok": results["on"],
             "thinking_off_ok": results["off"]}, notes)


def _probe_edits(client, cfg) -> tuple[dict, list[str]]:
    from .agent import EDIT_FORMAT
    task, check = modelcard._EDIT_TASKS[0]
    numbered = "\n".join(
        f"{i:>3} | {ln}"
        for i, ln in enumerate(modelcard._FIXTURE.splitlines(), 1))
    reply = _deep_chat(
        client,
        [{"role": "system", "content":
          "You are a code assistant. Complete the task.\n\n" + EDIT_FORMAT},
         {"role": "user", "content":
          f"SOURCE YOU REQUESTED\n\nsrc/m.py lines 1-5:\n{numbered}\n\n"
          f"TASK\n{task}"}],
        min(int(getattr(cfg, "max_tokens_answer", 3000) or 3000), 1500))
    blocks = modelcard.edits_mod.parse_edits(str(reply or ""))
    applied = (modelcard._apply_probe_blocks(modelcard._FIXTURE, blocks, cfg)
               if blocks else None)
    ok = applied is not None and bool(check(applied))
    return ({"edit_format": 1.0 if ok else 0.0},
            [] if ok else ["edit block did not anchor/apply"])


def _probe_prefix_reuse(client, cfg) -> tuple[dict, list[str]]:
    speed_msgs = [{"role": "user", "content":
                   modelcard._MICRO_SPEED_TEXT
                   + "\n\nSummarize the snippet in one sentence."}]
    _deep_chat(client, speed_msgs, 64)
    t1 = modelcard._micro_timing(client)
    _deep_chat(client, speed_msgs
               + [{"role": "assistant", "content": "OK."},
                  {"role": "user", "content":
                   "Reply with the single word OK."}], 8)
    hit = modelcard._micro_kv_hit(t1, modelcard._micro_timing(client))
    if hit is None:
        return ({}, ["server did not report timing data for prefix reuse"])
    return ({"kv_cache_hit_ok": bool(hit)},
            [] if hit else ["second call did not reuse the prefix"])


def _probe_latency(client, cfg) -> tuple[dict, list[str]]:
    speed_msgs = [{"role": "user", "content":
                   modelcard._MICRO_SPEED_TEXT
                   + "\n\nSummarize the snippet in one sentence."}]
    _deep_chat(client, speed_msgs, 64)
    t = modelcard._micro_timing(client)
    prefill, decode = modelcard._micro_speeds(t)
    out: dict = {}
    if prefill > 0:
        out["prefill_tok_per_s"] = prefill
    if decode > 0:
        out["decode_tok_per_s"] = decode
        out["tok_per_s"] = decode
    elapsed = _num(t.get("elapsed_s"))
    if elapsed is not None and elapsed > 0:
        out["latency_ms"] = round(elapsed * 1000.0, 1)
    if not out:
        return ({}, ["server did not report timing data"])
    if elapsed is None:
        return out, []
    return out, []


_DEEP_PROBE_FUNCS = {
    "usable_context": _probe_usable_context,
    "grounded_retrieval": _probe_grounded_retrieval,
    "tool_json_fidelity": _probe_tool_json_fidelity,
    "reasoning_controls": _probe_reasoning_controls,
    "edits": _probe_edits,
    "prefix_reuse": _probe_prefix_reuse,
    "latency": _probe_latency,
}


def run_deep_probes(client, cfg, *, probes=None, info=None, card=None,
                    hardware=None, overrides=None, budget_seconds=None) -> dict:
    """Run explicitly requested deep probes against ``client``.

    OPT-IN by construction: nothing in reports, profile listings, doctor or
    bounded first-use calibration calls this function. Each probe is wrapped
    so a failed call records ``status="failed"`` with no invented measurement
    and the resulting capability profile falls back conservatively.
    """
    selected = list(DEEP_PROBES) if probes is None else (
        [str(probes)] if isinstance(probes, str) else list(probes))
    unknown = [p for p in selected if p not in _DEEP_PROBE_FUNCS]
    if unknown:
        raise ValueError(f"unknown deep probe(s): {', '.join(unknown)}")
    started = time.monotonic()
    budget = None
    if budget_seconds is not None:
        budget = max(0.0, float(budget_seconds))
    records: dict = {}
    measurements: dict = {}
    failed: dict = {}
    notes: list[str] = []
    for probe in selected:
        if budget is not None and (time.monotonic() - started) >= budget:
            records[probe] = {
                "status": "deferred", "opted_in": True,
                "reason": "deep-probe budget exhausted", "seconds": 0.0}
            continue
        probe_started = time.monotonic()
        try:
            values, probe_notes = _DEEP_PROBE_FUNCS[probe](client, cfg)
        except Exception as exc:
            first = str(exc).splitlines()[0][:160] if str(exc) else ""
            err = f"{type(exc).__name__}: {first}" if first \
                else type(exc).__name__
            records[probe] = {
                "status": "failed", "opted_in": True, "error": err,
                "reason": err,
                "seconds": round(time.monotonic() - probe_started, 3)}
            failed[probe] = err
            continue
        elapsed = round(time.monotonic() - probe_started, 3)
        values = values if isinstance(values, dict) else {}
        notes = list(probe_notes or ())
        if not values:
            records[probe] = {
                "status": "unavailable", "opted_in": True,
                "reason": "; ".join(notes) or "probe produced no measurement",
                "seconds": elapsed, "notes": notes}
            continue
        measurements.update(values)
        records[probe] = {
            "status": "measured", "opted_in": True,
            "seconds": elapsed, "measurements": sorted(values),
            "notes": notes}
    # A probe that failed also poisons its domain when another probe did not
    # produce a value for it.
    for probe, err in failed.items():
        if probe in _DEEP_PROBE_FUNCS:
            failed.setdefault(probe, err)
    capabilities = bounded_initial_checks(
        cfg, card=card, info=info, hardware=hardware,
        measurements=measurements, overrides=overrides,
        failed={p: e for p, e in failed.items()
                if p in CAPABILITY_DOMAINS},
        deep=records)
    return {
        "version": CAPABILITY_VERSION,
        "mode": "deep",
        "opt_in": True,
        "probes": records,
        "measurements": measurements,
        "capabilities": capabilities,
        "elapsed_seconds": round(time.monotonic() - started, 3),
        "budget_seconds": budget,
    }


# ------------------------------------------------ WP-9624 adaptive local context
# Offline, data-only extensions: profile keying/invalidation, bounded
# capability + task tool planning, and an explicit opt-in contract.  No hosted
# routing, no automatic paid probes, no live model comparison.

def adaptive_profile_key(cfg=None, *, info=None, hardware=None, overrides=None,
                         **components):
    """Versioned calibration profile key (model/quantization/template/endpoint/
    server/hardware) from :mod:`pedacito.adaptive_context`."""
    from . import adaptive_context
    return adaptive_context.compute_profile_key(
        cfg, info=info, hardware=hardware, overrides=overrides, **components)


def validate_adaptive_profile(saved, cfg=None, *, info=None, hardware=None,
                              overrides=None, **components):
    """Validate/invalidate a saved profile key against current evidence."""
    from . import adaptive_context
    return adaptive_context.validate_profile_key(
        saved, cfg, info=info, hardware=hardware, overrides=overrides,
        **components)


def adaptive_calibration_report(cfg=None, *, info=None, hardware=None,
                                card=None, measurements=None, overrides=None,
                                task="", saved_key=None, capabilities=None,
                                available_tools=None):
    """Offline adaptive calibration report: profile key validation + bounded
    capability checks + task-aware tool plan.

    Deep probes remain opt-in through :func:`run_deep_probes`; this function
    never calls a client or starts a probe.
    """
    from . import adaptive_context
    if capabilities is None:
        capabilities = bounded_initial_checks(
            cfg, card=card, info=info, hardware=hardware,
            measurements=measurements, overrides=overrides)
    key = adaptive_profile_key(cfg, info=info, hardware=hardware,
                               overrides=overrides)
    validation = validate_adaptive_profile(
        saved_key, cfg, info=info, hardware=hardware, overrides=overrides)
    manual = adaptive_context.resolve_adaptive_overrides(cfg, overrides)
    tool_plan = adaptive_context.select_tool_plan(
        task, available_tools or (), capabilities=capabilities, cfg=cfg,
        overrides=manual)
    reasoning = adaptive_context.choose_reasoning_setting(
        capabilities, cfg=cfg, overrides=manual)
    return {
        "version": adaptive_context.ADAPTIVE_CONTEXT_VERSION,
        "offline_evidence": True,
        "live_comparison": adaptive_context.LIVE_MODEL_COMPARISON_STATUS,
        "profile_key": key,
        "profile_validation": validation,
        "capabilities": capabilities,
        "tool_plan": tool_plan,
        "reasoning": reasoning,
        "manual_overrides": sorted(manual),
        "probe_policy": {
            "automatic_paid_probes": False,
            "deep_probes_opt_in_only": True,
            "hosted_routing": "never silent; requires explicit WP-9613 consent",
        },
    }
