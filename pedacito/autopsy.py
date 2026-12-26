"""Deterministic autopsy of a finished run: why did it fail?

    from pedacito import autopsy
    result = autopsy.autopsy(root, "last")       # Autopsy(category, ...)

The autopsy reads only the typed events Pedacito already writes to
`<root>/.pedacito/events/*.jsonl` and never calls a model. Every event that
matches a category is a typed signal (a `step` whose observation carried a
known marker, a `gate_error`, a `task_budget`, ...); the category is the most
severe signal in the run, ties broken by the earliest `seq`, then by name.
When nothing matches, the answer is `unknown`: absence of evidence is never
turned into a diagnosis, and no model intent is inferred.

Evidence records are redacted and bounded: an id, seq, relative clock `t`,
kind, and a short whitelist of scalar fields. Raw observations, prompts,
tool output and free text never leave the log. Missing or old logs yield
`unknown` with `incomplete=True`.
"""

from __future__ import annotations

import getpass
import json
import os
import platform
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from . import __version__
from . import events as events_mod
from . import fileio, safety, security

CATEGORIES = (
    "unread_edit", "format_error", "truncation", "schema_rejection",
    "test_regression", "flake", "api_hallucination", "context_overflow",
    "permission_denial", "timeout", "budget_stop", "partial_batch",
    "edit_failed", "cancelled", "unknown",
)

# Higher is more severe. Only the category ranks; the evidence order is by seq.
SEVERITY = {
    "timeout": 8,
    "budget_stop": 7,
    "permission_denial": 6,
    "context_overflow": 6,
    "partial_batch": 6,
    "cancelled": 6,
    "format_error": 5,
    "schema_rejection": 5,
    "test_regression": 5,
    "edit_failed": 5,
    "unread_edit": 4,
    "api_hallucination": 4,
    "truncation": 3,
    "flake": 2,
}

# Kinds that close a run. Without one the run is incomplete (crashed,
# cancelled mid-flight, or its log was pruned).
TERMINAL_KINDS = frozenset({
    "exit", "finish", "prompt_finished", "prompt_error", "run_cancelled",
    "run_end",
})

# Observation markers produced by the tools themselves. Each is a stable
# harness message, not model text, so matching them is deterministic.
_OBS_MARKERS = (
    ("this task never read the file", "unread_edit"),
    ("denied by policy", "permission_denial"),
    ("timed out after", "timeout"),
    ("[truncated: context budget reached]", "truncation"),
)

_SCALAR_FIELDS = (
    "file", "action", "gate", "n", "step", "field", "stopped", "ok",
    "applied", "failed", "reconciled", "errors", "code", "obs_code", "phase",
    "rc", "steps", "signal", "reason_code", "timeout_s", "stage",
    "stop_reason",
)

# Scalar fields the trace inspector (pedacito.trace_store) correlates into a
# span tree: token/cache accounting, explicit durations, the KV-cache prefix
# hash, and gate/verify metadata. Additive to `_SCALAR_FIELDS`.
_TIMELINE_FIELDS = (
    "file", "action", "gate", "n", "step", "field", "stopped", "ok",
    "applied", "failed", "reconciled", "errors", "code", "obs_code", "phase",
    "rc", "steps", "signal", "reason_code", "timeout_s", "stage",
    "stop_reason",
    "prompt_tokens", "completion_tokens", "total_tokens", "reasoning_tokens",
    "cached_tokens", "cache_write_tokens", "tokens_in", "tokens_out",
    "cache_read_tokens", "duration_ms", "elapsed_ms", "seconds",
    "prefix_hash", "prefix_message_count", "model", "provider", "site",
    "finish", "reason", "decision", "kinds", "run_id", "section_count",
    "schema_actions", "cost", "thinking_level",
    "router_backend", "router_model", "router_route", "router_specialty",
    "router_confidence", "router_latency_ms", "router_fallback_reason",
    "wp_id", "campaign_id", "requested_level", "effective_level",
    "max_thinking_level", "clamped", "overridden", "allow_override",
    "source", "directive", "thinking_category",
    "root_task_id", "child_id", "attempt_id", "request_id",
    "workspace_revision", "strategy_reason", "useful_action",
    "cache_hit_measured", "usage_reported", "estimated",
    # WP-9801: the canonical execution-loop decision event's scalar fields
    # (signals stay in the recorded event; the trace inspector reads the rest).
    "mode", "selected_loop", "rationale", "override_applied",
    "fallback_from",
)

_NEXT_STEPS = {
    "unread_edit": ("read_file_before_edit",),
    "format_error": ("fix_syntax_then_retry",),
    "truncation": ("send_shorter_payload",),
    "schema_rejection": ("check_structured_output_support",),
    "test_regression": ("run_failing_test_scope",),
    "flake": ("rerun_or_quarantine_test",),
    "api_hallucination": ("verify_api_with_index",),
    "context_overflow": ("lower_context_or_fold",),
    "permission_denial": ("review_permissions",),
    "timeout": ("narrow_scope_or_raise_timeout",),
    "budget_stop": ("raise_budget_or_narrow_task",),
    "partial_batch": ("review_partial_edits",),
    "edit_failed": ("fix_gate_errors_then_retry",),
    "cancelled": ("rerun_to_completion",),
    "unknown": ("no_typed_evidence",),
}

_MAX_EVIDENCE = 12
_MAX_EVENTS_PER_FILE = 20000
_MAX_FILES = 8


@dataclass(frozen=True)
class Autopsy:
    category: str
    evidence: tuple[dict, ...]
    next_steps: tuple[str, ...]
    incomplete: bool
    first_useful_action_s: float | None = None
    first_useful_action_kind: str | None = None
    cache_hit_measured: float | None = None
    cache_hit_source: str = "unknown"


def classify_observation(text: str) -> str:
    """The category of one tool observation, or "" when it carries no known
    marker. Used at the gather step so the log records the cause, not the
    prose."""
    low = str(text or "")
    for marker, category in _OBS_MARKERS:
        if marker in low:
            return category
    return ""


def typed_category(ev: dict) -> str:
    """The category one typed event supports, or "" for an untyped event."""
    kind = str(ev.get("kind") or "")
    if kind in ("step", "tool_result"):
        code = str(ev.get("obs_code") or "")
        return code if code in SEVERITY else ""
    if kind == "payload_cut":
        return "truncation"
    if kind == "step_rejected":
        return "schema_rejection" if ev.get("reason") == "malformed" else ""
    if kind == "gate_error":
        if ev.get("gate") == "policy" or ev.get("obs_code") == "permission_denial":
            return "permission_denial"
        return "format_error" if ev.get("gate") == "syntax" else "edit_failed"
    if kind == "permission_decision":
        return "permission_denial" if str(ev.get("decision") or "").lower() == "deny" else ""
    if kind == "task":
        return "edit_failed" if int(ev.get("edits_failed") or 0) > 0 else ""
    if kind == "call":
        return "truncation" if str(ev.get("finish") or "").lower() == "length" else ""
    if kind == "prompt_error":
        return "edit_failed"
    if kind == "session_cancelled":
        reason = str(ev.get("reason") or "").lower()
        return "" if "daemon shutdown" in reason else "cancelled"
    if kind == "run_cancelled":
        return "cancelled"
    if kind == "finish":
        # A run that stopped early: a cancellation, timeout, budget stop,
        # truncation, or a non-OK finish whose gate errors were left unresolved.
        stop = str(ev.get("stop_reason") or ev.get("error") or "").lower()
        if "cancelled" in stop or "canceled" in stop:
            return "cancelled"
        if "timeout" in stop or "timed out" in stop:
            return "timeout"
        if any(tok in stop for tok in (
            "max_total_model_calls", "max_task_seconds",
            "max_task_completion_tokens", "budget",
        )):
            return "budget_stop"
        if "truncat" in stop or stop == "length":
            return "truncation"
        if ev.get("ok") is False:
            return "edit_failed"
        return ""
    if kind == "verify":
        if int(ev.get("errors") or 0) <= 0:
            return ""
        found = set(ev.get("kinds") or [])
        if "unread" in found:
            return "unread_edit"
        if "syntax" in found:
            return "format_error"
        return ""
    if kind == "task_budget":
        return "budget_stop"
    if kind in ("budget_stop", "timeout"):
        return kind
    if kind == "incremental_partial":
        # WP-8522 / BUG-005: an incremental batch whose failed blocks were all
        # reconciled (a later block on the same file landed) is NOT a partial
        # failure -- ``reconciled == failed`` means the final state is whole.
        failed = int(ev.get("failed") or 0)
        reconciled = int(ev.get("reconciled") or 0)
        if failed and reconciled >= failed:
            return ""
        return "partial_batch"
    if kind == "llm_error":
        code = str(ev.get("code") or "")
        return code if code in SEVERITY else ""
    if kind == "test_result":
        if ev.get("stopped") == "timeout":
            return "timeout"
        if ev.get("ok") is False and not ev.get("stopped"):
            return "test_regression"
        return ""
    if kind == "test_classified":
        return "flake" if ev.get("kind_label") == "flake" else ""
    return ""


def _read_file(path: Path) -> list[dict]:
    out: list[dict] = []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return out
    for line in lines[:_MAX_EVENTS_PER_FILE]:
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out


def _select_run(root: Path, run_id: str) -> tuple[list[dict], str, Path] | None:
    """`(events, key, source_file)` of one run. `last` is the newest log
    file's final session; any other value matches a session id, a session
    prefix, or a log file stem (the run's process). Every file is contained
    with `security.resolve_safe_path`, so an escaping symlink/junction is
    skipped."""
    try:
        d = security.resolve_safe_path(
            root, f".pedacito/{events_mod.EVENT_DIR}")
    except (security.SecurityError, OSError, ValueError):
        return None
    if not d.is_dir():
        return None
    try:
        files = sorted(d.glob("*.jsonl"), key=lambda p: p.name, reverse=True)
    except OSError:
        return None
    safe_files: list[tuple[Path, str]] = []
    for path in files[:_MAX_FILES]:
        rel = f".pedacito/{events_mod.EVENT_DIR}/{path.name}"
        try:
            safe_files.append((security.resolve_safe_path(root, rel),
                               path.name))
        except (security.SecurityError, OSError, ValueError):
            continue
    wanted = str(run_id or "last").strip() or "last"
    for path, _name in safe_files:
        evs = _read_file(path)
        if not evs:
            continue
        keys = [str(ev.get("session_id") or path.stem) for ev in evs]
        if wanted == "last":
            key = keys[-1]
        else:
            matched = [k for k in keys
                       if k == wanted or k.startswith(wanted)
                       or path.stem == wanted]
            if not matched:
                continue
            key = matched[-1]
        group = [ev for ev, k in zip(evs, keys) if k == key]
        return group, key, path
    return None


def _has_seq_gap(evs: list[dict]) -> bool:
    seqs = sorted({int(ev["seq"]) for ev in evs
                   if isinstance(ev.get("seq"), int) and ev["seq"] > 0})
    if not seqs:
        return False
    return len(seqs) != seqs[-1] - seqs[0] + 1


def _clean_scalar(value: Any) -> Any:
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return round(value, 3)
    text = str(value)
    return safety.redact(text)[:120]


def _entry(ev: dict, category: str, position: int, run_key: str) -> dict:
    seq = ev.get("seq")
    seq_val = int(seq) if isinstance(seq, int) and seq > 0 else None
    ident = f"{run_key}:{seq_val if seq_val is not None else position}"
    out: dict[str, Any] = {
        "id": safety.redact(ident)[:200],
        "seq": seq_val,
        "t": _clean_scalar(ev.get("t")),
        "kind": str(ev.get("kind") or "")[:60],
        "category": category,
    }
    for key in _SCALAR_FIELDS:
        if key in ev:
            value = _clean_scalar(ev[key])
            if isinstance(value, (list, dict)):
                continue
            out[key] = value
    return out


_LOOKUP_ACTIONS = frozenset({
    "read", "read_file", "grep", "search", "find", "glob", "list", "ls",
    "outline", "context", "symbol", "symbols", "definition", "references",
    "callers", "index", "map", "inspect", "git_status", "git_diff",
    "git_log", "diff", "api", "docs", "fetch", "fetch_url", "web_search",
    "lookup",
})
_EDIT_ACTIONS = frozenset({
    "edit", "edit_file", "write", "write_file", "patch", "apply",
    "replace", "create", "modify", "delete", "rename", "move", "codemod",
})
_TEST_ACTIONS = frozenset({
    "run_test", "test", "pytest", "repro", "test_repro",
})
_NON_USEFUL_KINDS = frozenset({
    "session_start", "run_start", "run_end", "exit", "finish",
    "prompt_report", "prompt_finished", "prompt_error",
    "spinner", "setup", "progress", "status", "heartbeat",
    "llm_start", "call", "step_rejected", "cached_failure",
    "budget_stop", "task_budget", "timeout",
    "run_cancelled", "session_cancelled",
    "thinking_policy", "campaign_wp_thinking",
    "gate_error", "llm_error",
})
_NON_USEFUL_ACTIONS = frozenset({
    "setup", "init", "spinner", "prose", "text", "plan", "status",
    "thinking", "done", "finish", "noop", "complete", "prefetch", "warmup",
})
_BAD_OBS_CODES = frozenset({
    "unread_edit", "permission_denial", "format_error", "truncation", "timeout",
})


def _num_t(val: Any) -> float:
    try:
        return float(val) if val is not None else 0.0
    except (TypeError, ValueError):
        return 0.0


def _classify_useful_action(ev: dict) -> str | None:
    """Return `"lookup"`, `"test_repro"`, `"edit"`, or None for non-useful events."""
    explicit = ev.get("useful_action")
    if explicit is False:
        return None
    if isinstance(explicit, str):
        norm = explicit.strip().lower()
        if norm in ("false", "0", "no", "none", ""):
            if norm in ("false", "0", "no"):
                return None
        elif norm in ("lookup", "read"):
            return "lookup"
        elif norm in ("test", "repro", "test_repro"):
            return "test_repro"
        elif norm == "edit":
            return "edit"
        else:
            return norm[:40]

    phase = str(ev.get("phase") or "").strip().lower()
    if phase == "setup" or ev.get("setup") is True:
        return None

    kind = str(ev.get("kind") or "").strip().lower()
    act = str(ev.get("action") or ev.get("name") or ev.get("tool") or "").strip().lower()

    if explicit is True:
        if act in _EDIT_ACTIONS or kind in ("task", "edit", "file_edit", "edit_applied"):
            return "edit"
        if act in _TEST_ACTIONS or kind == "test_result":
            return "test_repro"
        if act in _LOOKUP_ACTIONS:
            return "lookup"
        return act or kind or "action"

    if kind in _NON_USEFUL_KINDS:
        return None
    if act in _NON_USEFUL_ACTIONS:
        return None
    if kind == "step" and ev.get("n") == 0 and ev.get("auto") is True:
        return None

    if kind == "test_result":
        if ev.get("stopped") == "timeout" or ev.get("infra"):
            return None
        return "test_repro"

    if kind == "task":
        if int(ev.get("edits_ok") or 0) > 0 or ev.get("applied") is True:
            return "edit"
        return None

    if kind in ("step", "tool_result", "tool_call"):
        obs_code = str(ev.get("obs_code") or "").strip().lower()
        if obs_code in _BAD_OBS_CODES:
            return None
        if act in _TEST_ACTIONS:
            return "test_repro"
        if act in ("run", "shell", "run_command"):
            cmd = str(ev.get("command") or ev.get("cmd") or ev.get("detail") or "").lower()
            if any(tok in cmd for tok in (
                "pytest", "unittest", "npm test", "cargo test", "go test",
                "vitest", "jest", "test_",
            )):
                return "test_repro"
            return None
        if ev.get("error") or ev.get("ok") is False or ev.get("rejected"):
            return None
        if act in _LOOKUP_ACTIONS:
            return "lookup"
        if act in _EDIT_ACTIONS and int(ev.get("gate_errors") or 0) == 0:
            return "edit"

    return None


def _first_useful_action(evs: list[dict]) -> tuple[float | None, str | None]:
    """Return `(first_useful_action_s, first_useful_action_kind)` or `(None, None)`."""
    if not evs:
        return None, None
    ordered = sorted(
        enumerate(evs),
        key=lambda pair: (_num_t(pair[1].get("t")),
                          int(pair[1].get("seq") or 0) if isinstance(pair[1].get("seq"), int) else pair[0],
                          pair[0]),
    )
    first_kind = str(ordered[0][1].get("kind") or "").strip().lower()
    base_t = _num_t(ordered[0][1].get("t")) if first_kind in ("session_start", "run_start") else 0.0
    for _idx, ev in ordered:
        useful_kind = _classify_useful_action(ev)
        if useful_kind is not None:
            t_s = round(max(0.0, _num_t(ev.get("t")) - base_t), 3)
            return t_s, useful_kind
    return None, None


def _cache_hit_metrics(evs: list[dict]) -> tuple[float | None, str]:
    """Return `(cache_hit_measured, cache_hit_source)` without faking 0 for missing data."""
    explicit_vals: list[float] = []
    measured_prompt = 0
    measured_cached = 0
    saw_measured = False
    saw_estimated = False

    for ev in evs:
        is_est = (
            ev.get("estimated") is True
            or ev.get("usage_reported") is False
            or str(ev.get("cache_hit_source") or "").lower() == "estimated"
        )
        raw_measured = ev.get("cache_hit_measured")
        if (
            isinstance(raw_measured, (int, float))
            and not isinstance(raw_measured, bool)
            and not is_est
        ):
            explicit_vals.append(float(raw_measured))
            saw_measured = True
            continue

        kind = str(ev.get("kind") or "")
        if kind not in ("call", "llm_start", "task"):
            continue

        pt_raw = ev.get("prompt_tokens") if "prompt_tokens" in ev else ev.get("tokens_in")
        has_pt = (
            isinstance(pt_raw, (int, float))
            and not isinstance(pt_raw, bool)
            and int(pt_raw) > 0
        )
        if "cached_tokens" in ev and ev.get("cached_tokens") is not None:
            ct_raw = ev.get("cached_tokens")
            has_ct = isinstance(ct_raw, (int, float)) and not isinstance(ct_raw, bool)
        elif "cache_read_tokens" in ev and ev.get("cache_read_tokens") is not None:
            ct_raw = ev.get("cache_read_tokens")
            has_ct = isinstance(ct_raw, (int, float)) and not isinstance(ct_raw, bool)
        else:
            ct_raw = None
            has_ct = False

        if is_est:
            if has_pt or has_ct or "cache_hit" in ev:
                saw_estimated = True
            continue

        if has_pt and has_ct:
            measured_prompt += int(pt_raw)
            measured_cached += max(0, int(ct_raw))
            saw_measured = True
        elif "cache_hit" in ev and ev.get("cache_hit") is not None and kind == "task":
            saw_estimated = True

    if measured_prompt > 0 and saw_measured:
        return round(measured_cached / measured_prompt, 4), "measured"
    if explicit_vals:
        return round(sum(explicit_vals) / len(explicit_vals), 4), "measured"
    if saw_estimated:
        return None, "estimated"
    return None, "unknown"


def _is_zero_edit_run(evs: list[dict]) -> bool:
    """True when the run's events explicitly confirm zero applied edits."""
    saw_zero_signal = False
    for ev in evs:
        kind = str(ev.get("kind") or "")
        if "edits_applied" in ev:
            try:
                if int(ev.get("edits_applied") or 0) > 0:
                    return False
                saw_zero_signal = True
            except (TypeError, ValueError):
                pass
        if kind in ("task", "result"):
            if ev.get("applied") is True:
                return False
            if int(ev.get("edits_ok") or 0) > 0:
                return False
            changed = ev.get("changed") or ev.get("changed_files")
            if isinstance(changed, list) and len(changed) > 0:
                return False
            if ev.get("applied") is False or (
                "edits_ok" in ev and int(ev.get("edits_ok") or 0) == 0
            ):
                saw_zero_signal = True
        if kind == "finish":
            changed = ev.get("changed_files")
            if isinstance(changed, list):
                if len(changed) > 0:
                    return False
                saw_zero_signal = True
            if ev.get("applied") is False:
                saw_zero_signal = True
            stop = str(ev.get("stop_reason") or ev.get("error") or "").lower()
            if any(tok in stop for tok in (
                "no_progress", "max_no_progress", "no_edit", "zero_edit",
            )):
                saw_zero_signal = True
        if kind == "prompt_error":
            saw_zero_signal = True
    return saw_zero_signal


def _has_clean_terminal(evs: list[dict]) -> bool:
    """True when the log records an explicit clean completion without error/cancel."""
    for ev in evs:
        kind = str(ev.get("kind") or "")
        outcome = str(ev.get("outcome") or "").strip().lower()
        if outcome == "done" and ev.get("ok") is not False and not ev.get("error"):
            return True
        if kind in ("finish", "prompt_finished") and ev.get("ok") is True:
            if not ev.get("incomplete") and not ev.get("error"):
                return True
        if kind == "run_end":
            code = ev.get("code")
            if (code is None or code == 0) and not ev.get("error") and not ev.get("cancelled"):
                return True
        if kind == "exit":
            if ev.get("ok") is True and int(ev.get("code") or 0) == 0:
                return True
    return False


def _classify_events(evs: list[dict], run_key: str) -> Autopsy:
    """Pure event-list classification shared by `autopsy()` and `trace_store`."""
    useful_s, useful_kind = _first_useful_action(evs)
    cache_measured, cache_source = _cache_hit_metrics(evs)
    ranked: list[tuple[int, int, str, int, dict]] = []
    for position, ev in enumerate(evs):
        category = typed_category(ev)
        if not category:
            continue
        seq = ev.get("seq")
        seq_val = int(seq) if isinstance(seq, int) and seq > 0 else position
        ranked.append((-SEVERITY[category], seq_val, category, position, ev))
    has_gap = _has_seq_gap(evs)
    incomplete = (not any(str(ev.get("kind") or "") in TERMINAL_KINDS
                          for ev in evs)) or has_gap
    zero_edits = _is_zero_edit_run(evs)
    if not ranked:
        # Clean completed runs with no failure signals are complete (`incomplete=False`).
        clean_done = (not has_gap) and _has_clean_terminal(evs)
        if zero_edits and any(
            str(ev.get("kind") or "") in ("exit", "run_end")
            and int(ev.get("code") or 0) != 0
            for ev in evs
        ):
            fail_rows = [
                (position, ev) for position, ev in enumerate(evs)
                if str(ev.get("kind") or "") in ("task", "finish", "exit", "run_end")
            ]
            evidence = tuple(
                _entry(ev, "zero_edits", pos, run_key)
                for pos, ev in fail_rows[:_MAX_EVIDENCE]
            )
            steps = ("rerun_to_completion",)
            if incomplete:
                steps = steps + ("check_run_log_completeness",)
            return Autopsy(
                "zero_edits", evidence, steps, incomplete,
                first_useful_action_s=useful_s,
                first_useful_action_kind=useful_kind,
                cache_hit_measured=cache_measured,
                cache_hit_source=cache_source,
            )
        return Autopsy(
            "unknown", (), _NEXT_STEPS["unknown"], not clean_done,
            first_useful_action_s=useful_s,
            first_useful_action_kind=useful_kind,
            cache_hit_measured=cache_measured,
            cache_hit_source=cache_source,
        )
    ranked.sort(key=lambda row: (row[0], row[1], row[2]))
    chosen = ranked[0][2]
    if chosen == "edit_failed" and zero_edits:
        non_edit = [row for row in ranked if row[2] != "edit_failed"]
        if non_edit:
            non_edit.sort(key=lambda row: (row[0], row[1], row[2]))
            chosen = non_edit[0][2]
        else:
            chosen = "zero_edits"
    matching = [row for row in ranked if row[2] == chosen] if chosen != "zero_edits" else [
        row for row in ranked if row[2] == "edit_failed"
    ]
    matching.sort(key=lambda row: (row[1], row[3]))
    evidence = tuple(_entry(row[4], chosen, row[3], run_key)
                     for row in matching[:_MAX_EVIDENCE])
    steps = (
        ("rerun_to_completion",)
        if chosen == "zero_edits"
        else _NEXT_STEPS[chosen]
    )
    if incomplete:
        steps = steps + ("check_run_log_completeness",)
    return Autopsy(
        chosen, evidence, steps, incomplete,
        first_useful_action_s=useful_s,
        first_useful_action_kind=useful_kind,
        cache_hit_measured=cache_measured,
        cache_hit_source=cache_source,
    )


def autopsy(root: Path, run_id: str = "last") -> Autopsy:
    """Classify one run from its typed events. Pure with respect to models:
    it reads the local event logs and nothing else."""
    selected = _select_run(Path(root), run_id)
    if selected is None:
        return Autopsy("unknown", (), _NEXT_STEPS["unknown"], True)
    evs, run_key, _source = selected
    return _classify_events(evs, run_key)


def _file_started_at(path: Path) -> float:
    """Absolute start epoch seconds, parsed from the log-file name stamp
    (`YYYYmmdd-HHMMSS-pid.jsonl`), else the file's mtime, else 0.0."""
    try:
        date_part, time_part = path.stem.split("-")[:2]
        dt = datetime.strptime(f"{date_part}-{time_part}", "%Y%m%d-%H%M%S")
        return dt.replace(tzinfo=timezone.utc).timestamp()
    except (ValueError, IndexError, AttributeError):
        pass
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def timeline_events(root: Path, run_id: str = "last") -> tuple[tuple[dict, ...], str, float]:
    """`(events, run_key, started_at)`: structured, redacted per-run timeline
    events for the trace inspector.

    One dict per event with `seq`, `t`, `kind`, `category`, plus the scalar
    fields trace_store correlates (tokens, durations, prefix hash, gate/verify
    metadata). Read-only, zero model calls; every path is contained via
    `security.resolve_safe_path`. Missing/empty logs yield `((), "", 0.0)`.
    """
    selected = _select_run(Path(root), run_id)
    if selected is None:
        return (), "", 0.0
    evs, run_key, source = selected
    out: list[dict] = []
    for position, ev in enumerate(evs):
        seq = ev.get("seq")
        seq_val = int(seq) if isinstance(seq, int) and seq > 0 else position
        item: dict[str, Any] = {
            "seq": seq_val,
            "t": _clean_scalar(ev.get("t")),
            "kind": str(ev.get("kind") or "")[:60],
            "category": typed_category(ev),
        }
        for key in _TIMELINE_FIELDS:
            if key in ev:
                value = _clean_scalar(ev[key])
                if isinstance(value, (list, dict)):
                    continue
                item[key] = value
        out.append(item)
    return tuple(out), run_key, _file_started_at(source)


_RENDER_FIELDS = ("file", "action", "gate", "n", "field", "stopped",
                  "obs_code", "code", "errors", "applied", "failed", "ok",
                  "phase", "signal", "rc")


def render_evidence(item: dict) -> str:
    """One evidence record as a plain line (protocol values, not localized)."""
    seq = item.get("seq")
    bits = [f"#{seq if seq is not None else '-'}", str(item.get("kind") or "")]
    for key in _RENDER_FIELDS:
        if key in item:
            bits.append(f"{key}={item[key]}")
    return " ".join(bits)


def payload(result: Autopsy) -> dict:
    """JSON-ready form of an autopsy (stable ASCII ids; render labels with i18n)."""
    first_kind = getattr(result, "first_useful_action_kind", None)
    first_s = getattr(result, "first_useful_action_s", None)
    return {
        "category": result.category,
        "evidence": [dict(item) for item in result.evidence],
        "next_steps": list(result.next_steps),
        "incomplete": bool(result.incomplete),
        "first_useful_action": (
            {"t_s": first_s, "kind": first_kind}
            if first_kind is not None
            else None
        ),
        "first_useful_action_s": first_s,
        "first_useful_action_kind": first_kind,
        "cache_hit_measured": getattr(result, "cache_hit_measured", None),
        "cache_hit_source": getattr(result, "cache_hit_source", "unknown") or "unknown",
    }


# =====================================================================
# WP-5305: standardized shareable debug report
# =====================================================================
#
# Everything below is local and deterministic except the optional diagnosis
# pass. A packet is assembled from files already under the project root, each
# read through `security.resolve_safe_path`; every collected and synthesized
# string goes through `redact_debug_text` before it is stored or rendered.

DEBUG_REPORT_SCHEMA = "pedacito.debug-report/1"

DEBUG_CATEGORIES = (
    "Environment Blocker",
    "Capability/Config Mismatch",
    "Harness Bug",
    "Project Code Defect",
)

DEBUG_DIAGNOSIS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["findings", "suspected_cause_bucket", "next_actions"],
    "properties": {
        "findings": {
            "type": "array",
            "maxItems": 6,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["category", "summary", "citation", "evidence"],
                "properties": {
                    "category": {
                        "type": "string",
                        "enum": list(DEBUG_CATEGORIES),
                    },
                    "summary": {"type": "string", "maxLength": 240},
                    "citation": {"type": "string", "maxLength": 160},
                    "evidence": {"type": "string", "maxLength": 200},
                },
            },
        },
        "suspected_cause_bucket": {
            "type": "string",
            "enum": list(DEBUG_CATEGORIES) + ["Unverified"],
        },
        "next_actions": {
            "type": "array",
            "maxItems": 4,
            "items": {"type": "string", "maxLength": 160},
        },
    },
}

_MAX_FINDINGS = 6
_MAX_ACTIONS = 4
_MAX_LOG_LINES = 60
_MAX_LOG_LINE_CHARS = 500
_MAX_SESSIONS = 5
_MAX_PROMPT_REPORTS = 3
_MAX_JSON_LIST = 40
_MAX_JSON_KEYS = 60
_MAX_JSON_STRING = 400
_MAX_MODEL_PACKET_CHARS = 9000

_HEADER_RE = re.compile(
    r"(?im)\b(?P<name>Authorization|Proxy-Authorization|x-api-key|Cookie)"
    r"\s*:\s*(?P<value>[^\r\n]+)")
_HOME_WIN_RE = re.compile(
    r"(?i)\b[A-Za-z]:[\\/]+Users[\\/]+[^\\/\s\"'<>]+")
_HOME_POSIX_RE = re.compile(
    r"(?<![\w.])/(?:home|Users)/[^/\s\"'<>]+")
# Git-Bash/MSYS (`/c/Users/<name>`), WSL (`/mnt/c/Users/<name>`) and Cygwin
# (`/cygdrive/c/Users/<name>`) spellings of a Windows home directory. The
# `(?<![\w.])` guard keeps it from firing on a trailing component of a longer
# token (e.g. `x/mnt/c/Users/alice`), and the drive letter is one `[A-Za-z]`.
_HOME_MSYS_RE = re.compile(
    r"(?i)(?<![\w.])/(?:(?:mnt|cygdrive)/)?[A-Za-z]/Users/[^/\s\"'<>]+")
_TASK_CHECK_RE = re.compile(r"^\s*[-*]\s*\[([ xX!])\]\s*(.+?)\s*$")
_LOUD_RE = re.compile(r"(?i)\b(error|warn|failed|failure|traceback|exception)\b")

# Harness prompt dumps written verbatim to `log.txt` are not run evidence: they
# only crowd out the timestamped log tail. The interface-contract block is the
# largest offender, but the goal preamble and the "earlier notes" notice are
# the same class of noise.
_CONTRACT_START = "[PROJECT INTERFACE CONTRACTS"
_CONTRACT_END = "[END INTERFACE CONTRACTS]"
_LOG_NOISE_MARKERS = (
    "Earlier notes predate these writes",
    "ORIGINAL USER GOAL",
)


def _filter_log_lines(lines: list[str]) -> list[str]:
    """Drop interface-contract dumps and prompt boilerplate from log lines."""
    kept: list[str] = []
    in_contract = False
    for line in lines:
        if in_contract:
            if _CONTRACT_END in line:
                in_contract = False
            continue
        if _CONTRACT_START in line:
            in_contract = _CONTRACT_END not in line
            continue
        if any(marker in line for marker in _LOG_NOISE_MARKERS):
            continue
        kept.append(line)
    return kept


@dataclass(frozen=True)
class DebugFinding:
    """One diagnosis finding, cited against the packet it came from."""

    category: str
    summary: str
    citation: str
    evidence: str


@dataclass(frozen=True)
class DebugPacket:
    """The deterministic, redacted diagnostic snapshot for one project."""

    schema: str
    generated_at: str
    pedacito_version: str
    run_id: str
    autopsy: dict[str, Any]
    environment: dict[str, Any]
    capabilities: dict[str, Any]
    log_tail: tuple[str, ...]
    plan_progress: dict[str, Any]
    recent_sessions: tuple[dict[str, Any], ...]
    prompt_reports: tuple[dict[str, Any], ...]
    tool_stats: dict[str, Any]
    micro_facts: dict[str, Any]
    redaction_stats: dict[str, int]


@dataclass(frozen=True)
class DebugReport:
    """A rendered debug report plus the findings that shaped it."""

    schema: str
    packet: DebugPacket
    markdown: str
    findings: tuple[DebugFinding, ...]
    model_used: str
    model_status: str
    redaction_stats: dict[str, int]
    model_fallback_reason: str = ""


def _bump(stats: dict[str, int] | None, key: str, amount: int = 1) -> None:
    if stats is not None and amount:
        stats[key] = int(stats.get(key, 0)) + int(amount)


def _scrub_headers(text: str, stats: dict[str, int] | None) -> str:
    """Mask the value of HTTP authentication/cookie headers."""

    def repl(match: re.Match[str]) -> str:
        _bump(stats, "headers")
        return f"{match.group('name')}: <REDACTED>"

    return _HEADER_RE.sub(repl, text)


def _path_variants(path: Path) -> set[str]:
    """Native, forward-slash, MSYS (/c/...), and WSL (/mnt/c/...) spellings."""
    raw = str(path)
    variants = {raw, raw.replace("\\", "/"), Path(raw).as_posix()}
    fwd = raw.replace("\\", "/")
    match = re.match(r"^([A-Za-z]):/(.*)$", fwd)
    if match:
        drive = match.group(1).lower()
        rest = match.group(2)
        variants.add(f"/{drive}/{rest}")
        variants.add(f"/mnt/{drive}/{rest}")
        variants.add(f"/cygdrive/{drive}/{rest}")
    return {v for v in variants if len(v) > 3}


def _scrub_home(text: str, root: Path | None,
                stats: dict[str, int] | None) -> str:
    """Replace the project root with `<PROJECT>` before home with `<HOME>`.

    A project nested inside the home directory must be masked as `<PROJECT>`
    first; otherwise the home prefix wins and the private subpath leaks.
    Home paths outside the project still scrub to `<HOME>`.
    """
    out = text
    try:
        home = Path.home().resolve()
    except (OSError, RuntimeError):
        home = None
    resolved = None
    if root is not None:
        try:
            resolved = Path(root).expanduser().resolve()
        except (OSError, RuntimeError):
            resolved = None

    flags = re.IGNORECASE if os.name == "nt" else 0

    # Step A: the project root first (unless it is the home directory itself).
    if (resolved is not None and str(resolved) not in ("", os.sep)
            and (home is None or resolved != home)):
        project_hits = 0
        for variant in sorted(_path_variants(resolved), key=len, reverse=True):
            out, n = re.subn(re.escape(variant), "<PROJECT>", out,
                             flags=flags)
            project_hits += n
        _bump(stats, "project_paths", project_hits)

    # Step B: home, including all non-project paths under it.
    home_hits = 0
    if home is not None:
        for variant in sorted(_path_variants(home), key=len, reverse=True):
            out, n = re.subn(re.escape(variant), "<HOME>", out, flags=flags)
            home_hits += n
    out, n = _HOME_WIN_RE.subn("<HOME>", out)
    home_hits += n
    out, n = _HOME_POSIX_RE.subn("<HOME>", out)
    home_hits += n
    out, n = _HOME_MSYS_RE.subn("<HOME>", out)
    home_hits += n
    _bump(stats, "home_paths", home_hits)
    return out


def _usernames() -> tuple[str, ...]:
    names: set[str] = set()
    for candidate in (getpass.getuser(),
                      os.environ.get("USER"),
                      os.environ.get("USERNAME"),
                      os.environ.get("LOGNAME")):
        value = str(candidate or "").strip()
        if len(value) >= 2:
            names.add(value)
    try:
        home_name = Path.home().name.strip()
        if len(home_name) >= 2:
            names.add(home_name)
    except (OSError, RuntimeError):
        pass
    return tuple(sorted(names, key=len, reverse=True))


# Characters adjacent to a name that mean it is part of a larger token (word
# characters and the path/namespace separators `.`, `-`, `/`). A `\`
# (`DOMAIN\user`) or `=` (`user=alice`) is deliberately NOT a boundary
# blocker, so those forms scrub to `<USER>`, while `/usr/bin` and `/dev/null`
# are left intact.
_USERNAME_BOUNDARY = r"[\w.<>/-]"


def _scrub_usernames(text: str, stats: dict[str, int] | None) -> str:
    """Replace the OS account name(s) as standalone tokens with `<USER>`.

    Only a standalone token is scrubbed: `DOMAIN\\user` -> `DOMAIN\\<USER>`,
    `user=<name>` -> `user=<USER>`, and `run as <name>` -> `run as <USER>`.
    A name that is part of a path component (`/usr/bin`, `/dev/null`) or a
    larger token (`<name>-helper`, `<name>.txt`) is never corrupted: `/`,
    `-`, `.` and word characters are boundaries that suppress the match,
    while `\\` and `=` deliberately are not.
    """
    out = text
    total = 0
    flags = re.IGNORECASE if os.name == "nt" else 0
    for name in _usernames():
        pattern = re.compile(
            r"(?<!%s)%s(?!%s)" % (_USERNAME_BOUNDARY, re.escape(name),
                                  _USERNAME_BOUNDARY),
            flags)
        out, n = pattern.subn("<USER>", out)
        total += n
    _bump(stats, "usernames", total)
    return out


def _scrub_private_paths(text: str, stats: dict[str, int] | None) -> str:
    """Mask remaining absolute/home-like paths not already collapsed to
    `<HOME>` / `<PROJECT>` (e.g. an install or scratch path in a log line)."""
    from . import safety
    out, count = safety.redact_private_paths_counted(text, "<PATH>")
    _bump(stats, "private_paths", count)
    _bump(stats, "home_paths", count)
    return out


def redact_debug_text(text: str, *, root: Path | None = None,
                      stats: dict[str, int] | None = None) -> str:
    """Redact one debug-report string through the full local pipeline.

    Layers, in order: HTTP auth/cookie header scrubbing, `safety.redact` plus
    `security.scan_text_for_secrets` (the same pattern `export.scrub` uses),
    local home/project path scrubbing, remaining private absolute paths, and
    OS username scrubbing. A final scanner pass verifies the result and masks
    anything residual.
    """
    raw = str(text or "")
    if not raw:
        return raw
    out = _scrub_headers(raw, stats)
    from .export import scrub

    out = scrub(out, stats, redact_paths=False)
    out = _scrub_home(out, root, stats)
    out = _scrub_private_paths(out, stats)
    out = _scrub_usernames(out, stats)
    out = scrub(out, stats, redact_paths=False)
    return out


def _tool_version(argv: list[str]) -> str:
    """Run one argv-only version probe (never a shell) and return its line."""
    try:
        result = subprocess.run(
            argv, capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=2, shell=False,
            stdin=subprocess.DEVNULL, check=False)
    except (OSError, subprocess.SubprocessError, ValueError):
        return "not found"
    text = (result.stdout or result.stderr or "").strip().splitlines()
    if result.returncode != 0 or not text:
        return "not found"
    return text[0].strip()[:160] or "not found"


def probe_toolchain() -> dict[str, str]:
    """Versions of the tools this report can reasonably name.

    Each probe is an argv list with `shell=False` and `timeout=2`; an absent
    executable (or a probe that hangs/errors) is reported as `"not found"`.
    """
    return {
        "python": _tool_version([sys.executable, "--version"]),
        "git": _tool_version([shutil.which("git") or "git", "--version"]),
        "node": _tool_version([shutil.which("node") or "node", "--version"]),
        "npm": _tool_version([shutil.which("npm") or "npm", "--version"]),
        "playwright": _tool_version(
            [sys.executable, "-m", "playwright", "--version"]),
    }


def _resolve_project_file(root: Path, rel: str) -> Path | None:
    """One project file, contained and non-sensitive, or None."""
    try:
        path = security.resolve_safe_path(root, rel)
    except (security.SecurityError, OSError, ValueError):
        return None
    try:
        if security.is_sensitive_path(path):
            return None
    except Exception:
        return None
    return path


def _read_tail(path: Path, max_bytes: int = 65536) -> str:
    try:
        size = path.stat().st_size
        with path.open("rb") as handle:
            if size > max_bytes:
                handle.seek(size - max_bytes)
            data = handle.read()
    except OSError:
        return ""
    return data.decode("utf-8", "replace")


def _collect_log_tail(root: Path, max_lines: int,
                      stats: dict[str, int]) -> tuple[str, ...]:
    path = _resolve_project_file(root, ".pedacito/log.txt")
    if path is None or not path.is_file():
        return ()
    text = _read_tail(path)
    if not text:
        return ()
    raw_lines = text.splitlines()
    raw_lines = _filter_log_lines(raw_lines)
    loud = [ln for ln in raw_lines if _LOUD_RE.search(ln)]
    key_budget = max(1, max_lines // 2)
    key_lines = loud[-key_budget:]
    tail = raw_lines[-max(1, max_lines - len(key_lines)):]
    merged: list[str] = []
    for line in key_lines + tail:
        line = line.replace("```", "'''").strip()
        if not line:
            continue
        line = redact_debug_text(line, root=root, stats=stats)
        line = line[:_MAX_LOG_LINE_CHARS]
        if line not in merged:
            merged.append(line)
    return tuple(merged[:max(1, int(max_lines))])


def _collect_plan_progress(root: Path, cfg=None,
                           stats: dict[str, int] | None = None
                           ) -> dict[str, Any]:
    name = str(getattr(cfg, "auto_plan_file", "PLAN.md") or "PLAN.md")
    path = _resolve_project_file(root, name)
    result: dict[str, Any] = {
        "file": name, "total": 0, "done": 0, "failed": 0, "open": 0,
        "samples": [], "titles": [],
    }
    if path is None or not path.is_file():
        return result
    try:
        text = fileio.read_text(path)
    except OSError:
        return result
    for line in text.splitlines():
        match = _TASK_CHECK_RE.match(line)
        if match is None:
            continue
        box, title = match.group(1), match.group(2)
        result["total"] += 1
        if box in ("x", "X"):
            result["done"] += 1
        elif box == "!":
            result["failed"] += 1
        else:
            result["open"] += 1
            if len(result["samples"]) < 5:
                result["samples"].append(
                    redact_debug_text(title, root=root, stats=stats)[:160])
    result["titles"] = list(result["samples"])
    return result


_TASK_FIELD_RE = re.compile(r"(?m)^\*\*Task:\*\*[ \t]*(.*)$")
_CURRENT_TASK_RE = re.compile(r"(?m)^[ \t]*CURRENT TASK[ \t]*$")


def _session_task(text: str) -> str:
    """The user's real task title from a session log.

    Auto runs write the assembled worker prompt into `**Task:**`: the
    "ORIGINAL USER GOAL (background ...)" preamble first, then a `CURRENT TASK`
    heading and the actual step. Session listings must show the step title,
    never the boilerplate preamble.
    """
    match = _TASK_FIELD_RE.search(text)
    if match is None:
        return ""
    current = _CURRENT_TASK_RE.search(text, match.end())
    if current is not None:
        for line in text[current.end():].splitlines():
            if line.strip():
                return line.strip()
    first = match.group(1).strip()
    if first.startswith("ORIGINAL USER GOAL"):
        for line in text[match.end():].splitlines():
            if line.strip() and not line.startswith("**"):
                return line.strip()
        return ""
    return first


def _collect_recent_sessions(root: Path, stats: dict[str, int]
                             ) -> tuple[dict[str, Any], ...]:
    directory = _resolve_project_file(root, ".pedacito/sessions")
    if directory is None or not directory.is_dir():
        return ()
    rows: list[dict[str, Any]] = []
    try:
        files = sorted((p for p in directory.glob("*.md") if p.is_file()),
                       key=lambda p: p.name, reverse=True)
    except OSError:
        return ()
    for path in files[:_MAX_SESSIONS]:
        rel = f".pedacito/sessions/{path.name}"
        safe = _resolve_project_file(root, rel)
        if safe is None or not safe.is_file():
            continue
        try:
            text = fileio.read_text(safe)
        except OSError:
            continue
        task_match = _TASK_FIELD_RE.search(text)
        task = _session_task(text) if task_match else ""
        edits = sum(1 for line in text.splitlines()
                    if line.startswith(("- applied ", "- FAILED ")))
        clean_task = redact_debug_text(task, root=root, stats=stats)[:240]
        rows.append({
            "name": redact_debug_text(path.name, root=root, stats=stats),
            "task": clean_task,
            "summary": clean_task,
            "edits": edits,
        })
    return tuple(rows)


def _collect_prompt_reports(root: Path, stats: dict[str, int]
                            ) -> tuple[dict[str, Any], ...]:
    directory = _resolve_project_file(root, ".pedacito/prompt_reports")
    if directory is None or not directory.is_dir():
        return ()
    try:
        files = sorted((p for p in directory.glob("*.json") if p.is_file()),
                       key=lambda p: p.name, reverse=True)
    except OSError:
        return ()
    rows: list[dict[str, Any]] = []
    for path in files[:_MAX_PROMPT_REPORTS]:
        safe = _resolve_project_file(
            root, f".pedacito/prompt_reports/{path.name}")
        if safe is None or not safe.is_file():
            continue
        try:
            data = json.loads(fileio.read_text(safe))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        raw = data.get("report") if isinstance(data.get("report"), dict) \
            else data
        sections = raw.get("sections")
        if not isinstance(sections, list):
            sections = []
        tokens = 0
        for section in sections[:_MAX_JSON_LIST]:
            if not isinstance(section, dict):
                continue
            try:
                tokens += max(0, int(section.get("token_count") or 0))
            except (TypeError, ValueError):
                continue
        actions = raw.get("schema_actions")
        if not isinstance(actions, (list, tuple)):
            actions = []
        rows.append({
            "run_id": redact_debug_text(str(raw.get("run_id") or path.stem),
                                        root=root, stats=stats)[:160],
            "model": redact_debug_text(str(raw.get("model") or ""),
                                       root=root, stats=stats)[:160],
            "schema_actions": [
                redact_debug_text(str(a), root=root, stats=stats)[:80]
                for a in actions[:12]
            ],
            "sections": len(sections),
            "tokens": tokens,
            "token_count": tokens,
            "saved_at": redact_debug_text(str(data.get("saved_at") or ""),
                                          root=root, stats=stats)[:60],
        })
    return tuple(rows)


def _clean_json(value: Any, stats: dict[str, int], root: Path,
                depth: int = 0) -> Any:
    """A bounded, redacted JSON value (never raw project text)."""
    if depth > 5:
        return None
    if isinstance(value, str):
        return redact_debug_text(value, root=root, stats=stats)[
            :_MAX_JSON_STRING]
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    if isinstance(value, list):
        return [_clean_json(item, stats, root, depth + 1)
                for item in value[:_MAX_JSON_LIST]]
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key in list(value)[:_MAX_JSON_KEYS]:
            clean_key = redact_debug_text(str(key), root=root, stats=stats)[
                :120]
            out[clean_key] = _clean_json(value[key], stats, root, depth + 1)
        return out
    return redact_debug_text(str(value), root=root, stats=stats)[
        :_MAX_JSON_STRING]


def _redact_structure(value: Any, root: Path | None,
                      stats: dict[str, int] | None) -> Any:
    """Recursively redact strings inside a dict/list payload."""
    if isinstance(value, str):
        return redact_debug_text(value, root=root, stats=stats)
    if isinstance(value, dict):
        return {str(key): _redact_structure(item, root, stats)
                for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redact_structure(item, root, stats) for item in value]
    return value


def _collect_json_file(root: Path, rel: str,
                       stats: dict[str, int]) -> dict[str, Any]:
    path = _resolve_project_file(root, rel)
    if path is None or not path.is_file():
        return {}
    try:
        data = json.loads(fileio.read_text(path))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    cleaned = _clean_json(data, stats, root)
    return cleaned if isinstance(cleaned, dict) else {}


def _provider_label(cfg, root: Path,
                    stats: dict[str, int] | None = None) -> str:
    """A provider label, derived from `base_url` when `provider` is unset."""
    raw = str(getattr(cfg, "provider", "") or "").strip()
    if not raw:
        base_url = str(getattr(cfg, "base_url", "") or "").strip()
        if base_url:
            label = ""
            try:
                from .config import endpoints as endpoints_mod
                classify = getattr(endpoints_mod, "classify_endpoint", None)
                if callable(classify):
                    label = str(classify(base_url) or "")
            except Exception:
                label = ""
            if not label:
                try:
                    parsed = urlparse(base_url)
                except ValueError:
                    parsed = None
                label = (getattr(parsed, "hostname", "")
                         or getattr(parsed, "netloc", "") or base_url).strip()
            raw = label
    return redact_debug_text(raw, root=root, stats=stats)[:80]


def _capabilities(cfg, root: Path,
                  stats: dict[str, int] | None = None) -> dict[str, Any]:
    def flag(name: str, default: bool = False) -> bool:
        return bool(getattr(cfg, name, default))

    windows_sandbox = False
    sandbox_status = "unknown"
    sandbox_detail = ""
    try:
        from . import sandbox
        windows_sandbox = bool(sandbox.windows_sandbox_active(cfg, root=root))
        sandbox_status, sandbox_detail = sandbox.status(cfg, root)
    except Exception:
        pass
    return {
        "allow_shell": flag("allow_shell"),
        "allow_write": flag("allow_write"),
        "allow_browser": flag("allow_browser"),
        "allow_screenshots": flag("allow_screenshots"),
        "windows_sandbox": windows_sandbox,
        "sandbox_status": str(sandbox_status or "unknown")[:40],
        "sandbox_detail": redact_debug_text(str(sandbox_detail or ""),
                                            root=root, stats=stats)[:240],
        "verify_tests": flag("verify_tests"),
        "verify_dom": flag("verify_dom"),
        "model": redact_debug_text(str(getattr(cfg, "model", "") or ""),
                                   root=root, stats=stats)[:160],
        "provider": _provider_label(cfg, root, stats),
        "active_profile": redact_debug_text(
            str(getattr(cfg, "active_profile", "") or ""), root=root,
            stats=stats)[:80],
    }


def collect_debug_packet(root: Path, cfg=None, *, run_id: str = "last",
                         max_log_lines: int = 60) -> DebugPacket:
    """Assemble the deterministic, fully redacted diagnostic packet.

    Reads only files already under `root`; every read passes
    `security.resolve_safe_path` (an escaping symlink/junction is skipped) and
    every collected string passes `redact_debug_text`.
    """
    root = Path(root).expanduser()
    stats: dict[str, int] = {}
    lines = max(1, min(int(max_log_lines or 60), _MAX_LOG_LINES))
    try:
        version = str(__version__)
    except Exception:
        version = ""
    try:
        root_ok = root.resolve().is_dir()
    except (OSError, RuntimeError):
        root_ok = False
    result = _redact_structure(
        payload(autopsy(root, str(run_id or "last"))), root, stats)
    environment = {
        "os": platform.system().lower() or os.name,
        "platform": platform.platform(),
        "python": platform.python_version(),
        "toolchain": probe_toolchain(),
    }
    plan = _collect_plan_progress(root, cfg, stats) if root_ok else {
        "file": "PLAN.md", "total": 0, "done": 0, "failed": 0, "open": 0,
        "samples": [], "titles": [],
    }
    logs = _collect_log_tail(root, lines, stats) if root_ok else ()
    sessions = _collect_recent_sessions(root, stats) if root_ok else ()
    prompts = _collect_prompt_reports(root, stats) if root_ok else ()
    tool_stats = _collect_json_file(
        root, ".pedacito/tool_stats.json", stats) if root_ok else {}
    micro_facts = _collect_json_file(
        root, ".pedacito/micro_facts.json", stats) if root_ok else {}
    environment["platform"] = redact_debug_text(environment["platform"],
                                                root=root, stats=stats)
    environment["toolchain"] = {
        key: redact_debug_text(value, root=root, stats=stats)[:160]
        for key, value in environment["toolchain"].items()
    }
    capabilities = _capabilities(cfg, root, stats)
    return DebugPacket(
        schema=DEBUG_REPORT_SCHEMA,
        generated_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        pedacito_version=version,
        run_id=redact_debug_text(str(run_id or "last"), root=root,
                                 stats=stats)[:120],
        autopsy=result,
        environment=environment,
        capabilities=capabilities,
        log_tail=logs,
        plan_progress=plan,
        recent_sessions=sessions,
        prompt_reports=prompts,
        tool_stats=tool_stats,
        micro_facts=micro_facts,
        redaction_stats=dict(stats),
    )


def _finding(category: str, summary: str, citation: str, evidence: str,
             *, root: Path | None = None,
             stats: dict[str, int] | None = None) -> DebugFinding:
    return DebugFinding(
        category=category if category in DEBUG_CATEGORIES
        else "Harness Bug",
        summary=redact_debug_text(summary, root=root, stats=stats)[:240],
        citation=redact_debug_text(citation, root=root, stats=stats)[:160],
        evidence=redact_debug_text(evidence, root=root, stats=stats)[:200],
    )


_AUTOPSY_BUCKETS = {
    "timeout": "Environment Blocker",
    "budget_stop": "Capability/Config Mismatch",
    "permission_denial": "Capability/Config Mismatch",
    "context_overflow": "Capability/Config Mismatch",
    "schema_rejection": "Capability/Config Mismatch",
    "format_error": "Harness Bug",
    "truncation": "Capability/Config Mismatch",
    "test_regression": "Project Code Defect",
    "flake": "Project Code Defect",
    "unread_edit": "Project Code Defect",
    "edit_failed": "Harness Bug",
    "partial_batch": "Harness Bug",
    "unread": "Project Code Defect",
    "cancelled": "Environment Blocker",
    "api_hallucination": "Harness Bug",
    "zero_edits": "Capability/Config Mismatch",
}

_DEAD_TOOLS = ("playwright", "npm", "node", "git", "python")


def _deterministic_diagnosis(packet: DebugPacket
                             ) -> tuple[tuple[DebugFinding, ...], str,
                                        tuple[str, ...]]:
    """A safe, evidence-cited diagnosis with no model call."""
    findings: list[DebugFinding] = []
    autopsy_category = str(packet.autopsy.get("category") or "unknown")
    if autopsy_category != "unknown":
        category = _AUTOPSY_BUCKETS.get(autopsy_category, "Harness Bug")
        evidence = ""
        items = packet.autopsy.get("evidence") or []
        if items and isinstance(items[0], dict):
            evidence = render_evidence(items[0])
        findings.append(_finding(
            category,
            f"The deterministic autopsy classified the run as "
            f"{autopsy_category}.",
            f"autopsy:{autopsy_category}", evidence,
        ))
    toolchain = packet.environment.get("toolchain") or {}
    missing = [name for name in _DEAD_TOOLS
               if str(toolchain.get(name) or "") == "not found"]
    if missing:
        findings.append(_finding(
            "Environment Blocker",
            "Toolchain probe did not find: " + ", ".join(missing) + ".",
            "env:toolchain", ", ".join(missing),
        ))
    retired_marker = "verification check retired (environment blocker):"
    retired_line = next(
        ((index, line) for index, line in enumerate(packet.log_tail, 1)
         if retired_marker in str(line).lower()), None)
    if retired_line is not None:
        index, line = retired_line
        summary = ("A verification check was retired because the environment "
                   "blocked it.")
        duplicate = any(f.category == "Environment Blocker"
                        and f.summary == summary for f in findings)
        if not duplicate:
            findings.append(_finding(
                "Environment Blocker", summary, f"log:{index}", line,
            ))
    if packet.autopsy.get("incomplete") and not findings:
        findings.append(_finding(
            "Harness Bug",
            "The run log is incomplete, so no typed failure cause could be "
            "confirmed.",
            "autopsy:incomplete", "no terminal event or sequence gap",
        ))
    bucket = "Unverified"
    if findings:
        categories = {finding.category for finding in findings}
        bucket = categories.pop() if len(categories) == 1 else "Unverified"
    steps = [str(step) for step in (packet.autopsy.get("next_steps") or [])]
    actions = tuple(steps[:_MAX_ACTIONS]) or (
        ("review_environment_and_config",) if not findings
        else ("review_cited_evidence",))
    return tuple(findings[:_MAX_FINDINGS]), bucket, actions


def _packet_model(packet: DebugPacket) -> str:
    model = str(packet.capabilities.get("model") or "")
    if model:
        return model
    return str(packet.environment.get("model") or "")


def _model_prompt(packet: DebugPacket,
                  stats: dict[str, int] | None = None) -> str:
    data = {
        "autopsy": packet.autopsy,
        "environment": packet.environment,
        "capabilities": packet.capabilities,
        "log_tail": list(packet.log_tail)[-40:],
        "plan_progress": packet.plan_progress,
        "recent_sessions": list(packet.recent_sessions),
        "prompt_reports": list(packet.prompt_reports),
        "tool_stats": packet.tool_stats,
        "micro_facts": packet.micro_facts,
    }
    text = json.dumps(data, ensure_ascii=False, sort_keys=True, default=str)
    return redact_debug_text(text, stats=stats)[:_MAX_MODEL_PACKET_CHARS]


def _extract_json_reply(reply: Any) -> Any:
    if isinstance(reply, dict):
        return reply
    text = str(reply or "").strip()
    if not text:
        return None
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        return json.loads(text[start:end + 1])
    except ValueError:
        return None


def _validate_diagnosis(data: Any, *, root: Path,
                        stats: dict[str, int] | None = None
                        ) -> tuple[tuple[DebugFinding, ...], str,
                                   tuple[str, ...]] | None:
    if not isinstance(data, dict):
        return None
    raw_findings = data.get("findings")
    raw_actions = data.get("next_actions")
    if not isinstance(raw_findings, list) or not isinstance(raw_actions, list):
        return None
    findings: list[DebugFinding] = []
    for raw in raw_findings[:_MAX_FINDINGS]:
        if not isinstance(raw, dict):
            continue
        category = str(raw.get("category") or "").strip()
        if category not in DEBUG_CATEGORIES:
            continue
        summary = str(raw.get("summary") or "").strip()
        if not summary:
            continue
        raw_ev = raw.get("evidence")
        ev_text = (", ".join(str(x).strip() for x in raw_ev if str(x).strip())
                   if isinstance(raw_ev, list) else str(raw_ev or ""))
        findings.append(_finding(
            category, summary, str(raw.get("citation") or ""),
            ev_text, root=root, stats=stats))
    if raw_findings and not findings:
        return None
    bucket = str(data.get("suspected_cause_bucket") or "").strip()
    if bucket not in DEBUG_CATEGORIES + ("Unverified",):
        bucket = "Unverified"
    actions: list[str] = []
    for raw in raw_actions[:_MAX_ACTIONS]:
        action = redact_debug_text(str(raw or ""), root=root, stats=stats)[:160]
        if action:
            actions.append(action)
    return tuple(findings), bucket, tuple(actions)


def _call_model(client, cfg, packet: DebugPacket,
                stats: dict[str, int] | None) -> Any:
    messages = [
        {"role": "system", "content": (
            "You are a careful bug-triage assistant for Pedacito. Read the "
            "redacted diagnostic packet and reply with ONE strict JSON object "
            "that matches the schema. Use only evidence present in the packet; "
            "when it is insufficient set suspected_cause_bucket to "
            "\"Unverified\". Every finding must cite a packet location such as "
            "autopsy:timeout, log:12, plan:task-3, or env:toolchain.git. "
            "Never invent logs, secrets, commands, or prose outside the JSON."
        )},
        {"role": "user", "content": (
            "SCHEMA:\n"
            + json.dumps(DEBUG_DIAGNOSIS_SCHEMA, ensure_ascii=False,
                         sort_keys=True)
            + "\n\nPACKET:\n" + _model_prompt(packet, stats)
        )},
    ]
    budget = 900
    try:
        configured = int(getattr(cfg, "max_tokens_answer", 0) or 0)
        if configured > 0:
            budget = max(256, min(budget, configured))
    except (TypeError, ValueError):
        pass
    try:
        return client.chat(messages, max_tokens=budget,
                           json_schema=DEBUG_DIAGNOSIS_SCHEMA, stream=False)
    except TypeError:
        # Minimal mock clients often accept only (messages, max_tokens).
        return client.chat(messages, max_tokens=budget)


def debrief_header(cfg: Any = None, default: str = "Autopsy Debrief") -> str:
    """Resolve the autopsy/debrief header via the active Persona Pack."""
    if cfg is None:
        return default
    try:
        from .personas import persona_label
        return persona_label(cfg, "debrief_header", default)
    except Exception:
        return default


def synthesize_debug_report(packet: DebugPacket, *, client=None, cfg=None,
                            use_model: bool = True) -> DebugReport:
    """Turn a packet into findings + fixed-section Markdown.

    `use_model=False` is entirely offline. Any model failure, malformed JSON,
    or finding outside `DEBUG_CATEGORIES` falls back to the deterministic
    diagnosis instead of raising; `model_status` records which happened.
    """
    stats = dict(packet.redaction_stats)
    attempted = bool(use_model and (client is not None or cfg is not None))
    findings: tuple[DebugFinding, ...] = ()
    bucket = "Unverified"
    actions: tuple[str, ...] = ()
    status = "skipped"
    fallback_reason = ""
    if attempted:
        try:
            active = client
            if active is None:
                from .llm import LLMClient
                active = LLMClient(cfg)
            parsed = _validate_diagnosis(
                _extract_json_reply(_call_model(active, cfg, packet, stats)),
                root=None, stats=stats)
            if parsed is None:
                status = "fallback"
                fallback_reason = "model reply did not match diagnosis schema"
            else:
                findings, bucket, actions = parsed
                status = "ok"
        except Exception as exc:
            status = "fallback"
            fallback_reason = f"{type(exc).__name__}: {exc}"
    if fallback_reason:
        fallback_reason = redact_debug_text(
            fallback_reason, root=None, stats=stats).strip()[:160]
    if status != "ok":
        findings, bucket, actions = _deterministic_diagnosis(packet)
    model_used = _packet_model(packet)
    markdown = render_debug_report_md(
        packet, findings, suspected_cause_bucket=bucket,
        next_actions=actions, model_used=model_used, model_status=status,
        model_fallback_reason=fallback_reason,
        persona_header=debrief_header(cfg, ""))
    markdown = redact_debug_text(markdown, stats=stats)
    return DebugReport(
        schema=DEBUG_REPORT_SCHEMA,
        packet=packet,
        markdown=markdown,
        findings=findings,
        model_used=model_used,
        model_status=status,
        redaction_stats=dict(stats),
        model_fallback_reason=fallback_reason,
    )


def _md_bool(value: Any) -> str:
    return "yes" if bool(value) else "no"


def _md_escape_line(value: Any) -> str:
    text = str(value if value is not None else "")
    return text.replace("```", "'''").rstrip()


def render_debug_report_md(
    packet: DebugPacket,
    findings: tuple[DebugFinding, ...],
    *,
    suspected_cause_bucket: str = "Unverified",
    next_actions: tuple[str, ...] = (),
    model_used: str = "",
    model_status: str = "skipped",
    model_fallback_reason: str = "",
    persona_header: str = "",
) -> str:
    """The fixed, GitHub-issue/email-ready Markdown for one packet."""
    env = packet.environment
    toolchain = env.get("toolchain") or {}
    caps = packet.capabilities
    plan = packet.plan_progress
    lines: list[str] = [
        "# Pedacito Debug Report",
        "",
        *([f"- Debrief: {_md_escape_line(persona_header)}"] if persona_header else []),
        f"- Schema: `{packet.schema}`",
        f"- Generated: `{packet.generated_at}`",
        f"- Pedacito: `{packet.pedacito_version or 'unknown'}`",
        f"- Run: `{packet.run_id}`",
        "- Sharing: local, redacted, and manual only; nothing was uploaded.",
        "",
        "## Environment & Config",
        "",
        f"- OS: {env.get('os', '')}",
        f"- Platform: {env.get('platform', '')}",
        f"- Python: {env.get('python', '')}",
        f"- Model: {caps.get('model', '') or '(unset)'}",
        f"- Provider: {caps.get('provider', '') or '(unset)'}",
        f"- Active profile: {caps.get('active_profile', '') or '(unset)'}",
        "- Toolchain:",
    ]
    for name in ("python", "git", "node", "npm", "playwright"):
        lines.append(f"  - {name}: {toolchain.get(name, 'not found')}")
    lines += [
        "- Capabilities:",
        f"  - allow_shell: {_md_bool(caps.get('allow_shell'))}",
        f"  - allow_write: {_md_bool(caps.get('allow_write'))}",
        f"  - allow_browser: {_md_bool(caps.get('allow_browser'))}",
        f"  - allow_screenshots: {_md_bool(caps.get('allow_screenshots'))}",
        f"  - windows_sandbox: {_md_bool(caps.get('windows_sandbox'))}",
        f"  - sandbox_status: {caps.get('sandbox_status', 'unknown')}",
        f"  - verify_tests: {_md_bool(caps.get('verify_tests'))}",
        f"  - verify_dom: {_md_bool(caps.get('verify_dom'))}",
        "",
        "## Failure Timeline",
        "",
        f"- Autopsy category: `{packet.autopsy.get('category', 'unknown')}`",
        f"- Autopsy incomplete: {_md_bool(packet.autopsy.get('incomplete'))}",
        (f"- Plan: {plan.get('done', 0)} done, {plan.get('failed', 0)} "
         f"failed, {plan.get('open', 0)} open of {plan.get('total', 0)}"),
        "",
        "Recent log lines (error/warn plus tail, redacted):",
        "",
        "```text",
    ]
    log_tail = list(packet.log_tail) or ["(no log tail available)"]
    lines.extend(_md_escape_line(line) for line in log_tail)
    lines += ["```", ""]
    samples = plan.get("samples") or []
    if samples:
        lines.append("Open plan samples:")
        lines.extend(f"- {_md_escape_line(title)}" for title in samples)
        lines.append("")
    if packet.recent_sessions:
        lines.append("Recent sessions:")
        for row in packet.recent_sessions:
            lines.append(
                f"- {row.get('name', '')} — {row.get('task', '')} "
                f"({row.get('edits', 0)} edit(s))")
        lines.append("")
    if packet.prompt_reports:
        lines.append("Prompt reports:")
        for row in packet.prompt_reports:
            lines.append(
                f"- {row.get('run_id', '')}: {row.get('sections', 0)} "
                f"section(s), {row.get('tokens', 0)} token(s), "
                f"model {row.get('model', '') or '(unset)'}")
        lines.append("")

    lines += ["## Classified Findings", ""]
    if not findings:
        lines += ["No classified findings were produced.", ""]
    for index, finding in enumerate(findings, 1):
        lines += [
            f"### {index}. {finding.category}: {finding.summary}",
            "",
            f"- Citation: `{finding.citation or 'none'}`",
            f"- Evidence: {finding.evidence or '(none)'}",
            "",
        ]
    lines += [
        f"- Model: {model_used or '(unset)'}",
        f"- Model status: `{model_status}`",
    ]
    if model_fallback_reason:
        lines.append(
            f"- Fallback reason: {_md_escape_line(model_fallback_reason)}")
    lines += [
        "",
        "## Suspected Harness vs. Environment Causes",
        "",
        f"- Suspected bucket: **{suspected_cause_bucket}**",
        "",
        "Next actions:",
    ]
    if next_actions:
        lines.extend(f"- {_md_escape_line(action)}" for action in next_actions)
    else:
        lines.append("- Review the cited evidence and share the report.")
    lines += [
        "",
        "These findings are hypotheses grounded in the packet above, not "
        "certainties. An `Unverified` bucket means the evidence was not "
        "sufficient to place the cause.",
        "",
        "## Redacted Evidence Excerpts",
        "",
    ]
    evidence = packet.autopsy.get("evidence") or []
    if evidence:
        for item in evidence:
            if isinstance(item, dict):
                lines.append(f"- `{render_evidence(item)}`")
    else:
        lines.append("- No typed autopsy evidence was recorded.")
    lines += [
        "",
        "Redaction summary:",
        f"- redacted: {int(packet.redaction_stats.get('redacted', 0))}",
        f"- masked secrets: {int(packet.redaction_stats.get('masked', 0))}",
        f"- home paths: {int(packet.redaction_stats.get('home_paths', 0))}",
        f"- project paths: {int(packet.redaction_stats.get('project_paths', 0))}",
        f"- private paths: {int(packet.redaction_stats.get('private_paths', 0))}",
        f"- auth headers: {int(packet.redaction_stats.get('headers', 0))}",
        f"- usernames: {int(packet.redaction_stats.get('usernames', 0))}",
        "",
        "_This report never contacts GitHub or any other service. Review it "
        "before pasting it into an issue, chat, or email._",
        "",
    ]
    return redact_debug_text("\n".join(lines), root=None)


def generate_debug_report(root: Path, cfg=None, *, run_id: str = "last",
                          client=None, use_model: bool = True) -> DebugReport:
    """Collect a packet and synthesize the report (offline when asked)."""
    packet = collect_debug_packet(root, cfg, run_id=run_id)
    return synthesize_debug_report(packet, client=client, cfg=cfg,
                                   use_model=use_model)


def _redacted_payload(value: Any, stats: dict[str, int]) -> Any:
    if isinstance(value, str):
        return redact_debug_text(value, stats=stats)
    if isinstance(value, dict):
        return {str(key): _redacted_payload(item, stats)
                for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redacted_payload(item, stats) for item in value]
    return value


def debug_report_payload(report: DebugReport) -> dict[str, Any]:
    """JSON-ready form of a report; every string is redacted again."""
    from dataclasses import asdict

    stats = dict(report.redaction_stats)
    data = {
        "schema": report.schema,
        "packet": asdict(report.packet),
        "markdown": report.markdown,
        "findings": [asdict(finding) for finding in report.findings],
        "model_used": report.model_used,
        "model_status": report.model_status,
        "model_fallback_reason": report.model_fallback_reason,
        "redaction_stats": stats,
    }
    cleaned = _redacted_payload(data, stats)
    cleaned["redaction_stats"] = stats
    return cleaned
