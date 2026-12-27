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
import hashlib
import hmac
import json
import math
import os
import platform
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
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
    diagnostic_record: dict[str, Any] | None = None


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
        replacement = f"{match.group('name')}: <REDACTED>"
        if match.group(0) == replacement:
            return match.group(0)
        _bump(stats, "headers")
        return replacement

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


def collect_debug_packet(root: Path | None, cfg=None, *,
                         run_id: str = "last",
                         max_log_lines: int = 60) -> DebugPacket:
    """Assemble the deterministic, fully redacted diagnostic packet.

    Reads only files already under `root`; every read passes
    `security.resolve_safe_path` (an escaping symlink/junction is skipped) and
    every collected string passes `redact_debug_text`. `root=None` (no active
    project) still produces a complete, offline packet without touching disk.
    """
    root_path = Path(root).expanduser() if root is not None else None
    stats: dict[str, int] = {}
    lines = max(1, min(int(max_log_lines or 60), _MAX_LOG_LINES))
    try:
        version = str(__version__)
    except Exception:
        version = ""
    try:
        root_ok = bool(root_path is not None and root_path.resolve().is_dir())
    except (OSError, RuntimeError):
        root_ok = False
    result = _redact_structure(
        payload(autopsy(root_path, str(run_id or "last")))
        if root_path is not None
        else payload(Autopsy("unknown", (), _NEXT_STEPS["unknown"], True)),
        root_path, stats)
    environment = {
        "os": platform.system().lower() or os.name,
        "platform": platform.platform(),
        "python": platform.python_version(),
        "toolchain": probe_toolchain(),
    }
    plan = (_collect_plan_progress(root_path, cfg, stats) if root_ok else {
        "file": "PLAN.md", "total": 0, "done": 0, "failed": 0, "open": 0,
        "samples": [], "titles": [],
    })
    logs = _collect_log_tail(root_path, lines, stats) if root_ok else ()
    sessions = _collect_recent_sessions(root_path, stats) if root_ok else ()
    prompts = _collect_prompt_reports(root_path, stats) if root_ok else ()
    tool_stats = _collect_json_file(
        root_path, ".pedacito/tool_stats.json", stats) if root_ok else {}
    micro_facts = _collect_json_file(
        root_path, ".pedacito/micro_facts.json", stats) if root_ok else {}
    environment["platform"] = redact_debug_text(environment["platform"],
                                                root=root_path, stats=stats)
    environment["toolchain"] = {
        key: redact_debug_text(value, root=root_path, stats=stats)[:160]
        for key, value in environment["toolchain"].items()
    }
    capabilities = _capabilities(cfg, root_path, stats)
    doctor_findings: list[dict] = []
    doctor_report = None
    if cfg is not None:
        try:
            from . import doctor as doctor_mod
            doctor_report = doctor_mod.run_checks(
                cfg, now=time.time())
            doctor_findings = list(doctor_report.get("findings") or ())
        except Exception:
            doctor_report = None
    record = build_diagnostic_record(
        root_path, str(run_id or "last"), cfg=cfg,
        doctor_findings=doctor_findings,
        doctor_report=doctor_report,
        timeline_limit=40)
    record = _redact_structure(dict(record), root_path, stats)
    return DebugPacket(
        schema=DEBUG_REPORT_SCHEMA,
        generated_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        pedacito_version=version,
        run_id=redact_debug_text(str(run_id or "last"), root=root_path,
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
        diagnostic_record=record,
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
    plan = dict(packet.plan_progress or {})
    plan["samples"] = []
    plan["titles"] = []
    sessions = []
    for row in packet.recent_sessions or ():
        if isinstance(row, dict):
            clean = dict(row)
            clean["task"] = ""
            clean["summary"] = ""
            sessions.append(clean)
    data = {
        "autopsy": packet.autopsy,
        "environment": packet.environment,
        "capabilities": packet.capabilities,
        "log_tail": list(packet.log_tail)[-40:],
        "plan_progress": plan,
        "recent_sessions": sessions,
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


def synthesize_debug_report(
        packet: DebugPacket, *, client=None, cfg=None,
        use_model: bool = True, hosted_consent: bool = False,
        preview_token: str | None = None,
        max_cost: float | None = None,
        consent_root: Path | None = None) -> DebugReport:
    """Turn a packet into findings + fixed-section Markdown.

    `use_model=False` is entirely offline. Any model failure, malformed JSON,
    or finding outside `DEBUG_CATEGORIES` falls back to the deterministic
    diagnosis instead of raising; `model_status` records which happened.

    WP-9805A: a cfg-only model call requires an explicit one-use hosted consent
    preview token and a finite positive max-cost cap. A caller-injected
    `client` remains an explicit dependency for unit/CLI seams.
    """
    if isinstance(packet.autopsy, Autopsy):
        from dataclasses import replace
        packet = replace(packet, autopsy=payload(packet.autopsy))
    stats = dict(packet.redaction_stats)
    attempted = bool(use_model and client is not None and not hosted_consent)
    refusal_reason = ""
    hosted_payload_info: dict[str, Any] | None = None
    hosted_cap: float | None = None
    if use_model and hosted_consent and preview_token:
        record = packet.diagnostic_record or {}
        raw_cap = max_cost if max_cost is not None \
            else (getattr(cfg, "max_cost", None) if cfg is not None else None)
        cap = _coerce_max_cost(raw_cap)
        if cap is None:
            refusal_reason = (
                "hosted diagnostic assistance requires a finite "
                "max_cost cap > 0")
        elif client is None and cfg is None:
            refusal_reason = (
                "hosted diagnostic assistance needs a configured model "
                "client")
        else:
            payload_info = hosted_assist_payload(record, root=consent_root)
            if not _consume_hosted_consent(
                    preview_token, payload_info["payload_sha256"], cap,
                    consent_root):
                refusal_reason = (
                    "hosted consent token is invalid, expired or already "
                    "used")
            else:
                attempted = True
                hosted_payload_info = payload_info
                hosted_cap = cap
    elif use_model and client is None:
        refusal_reason = (
            "hosted diagnostic assistance requires explicit one-use "
            "consent and an exact payload preview; initial diagnosis is "
            "local-only")
    findings: tuple[DebugFinding, ...] = ()
    bucket = "Unverified"
    actions: tuple[str, ...] = ()
    status = "refused" if (use_model and refusal_reason) else "skipped"
    fallback_reason = refusal_reason
    if attempted:
        try:
            active = client
            if active is None:
                import copy
                from .llm import LLMClient
                run_cfg = cfg
                if run_cfg is not None and hosted_cap is not None:
                    try:
                        run_cfg = copy.copy(run_cfg)
                        run_cfg.max_cost = hosted_cap
                    except Exception:
                        run_cfg = cfg
                active = LLMClient(run_cfg)
            if hosted_payload_info is not None:
                messages, budget = _hosted_messages(
                    hosted_payload_info["payload_text"])
                try:
                    reply = active.chat(
                        messages, max_tokens=budget,
                        json_schema=DEBUG_DIAGNOSIS_SCHEMA, stream=False)
                except TypeError:
                    reply = active.chat(messages, max_tokens=budget)
                raw_reply = reply
            else:
                raw_reply = _call_model(active, cfg, packet, stats)
            parsed = _validate_diagnosis(
                _extract_json_reply(raw_reply),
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
    if isinstance(packet.autopsy, Autopsy):
        from dataclasses import replace
        packet = replace(packet, autopsy=payload(packet.autopsy))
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
    if packet.recent_sessions:
        lines.append("Recent sessions:")
        for row in packet.recent_sessions:
            lines.append(
                f"- {row.get('name', '')} "
                f"({row.get('edits', 0)} edit(s); prompt text omitted)")
        lines.append("")
    if packet.prompt_reports:
        lines.append("Prompt reports:")
        for row in packet.prompt_reports:
            lines.append(
                f"- {row.get('run_id', '')}: {row.get('sections', 0)} "
                f"section(s), {row.get('tokens', 0)} token(s), "
                f"model {row.get('model', '') or '(unset)'}")
        lines.append("")

    record = packet.diagnostic_record or {}
    if record:
        lines += [
            "## Structured Diagnosis",
            "",
            f"- Failure class: `{record.get('failure_class', 'unknown')}`",
            f"- Healthy: {_md_bool(record.get('healthy'))}",
            f"- Model calls: {int(record.get('model_calls', 0) or 0)}",
            f"- Network calls: {int(record.get('network_calls', 0) or 0)}",
            f"- Selected action: {_md_escape_line(record.get('selected_action') or '(none)')}",
            f"- Run: {_md_escape_line(record.get('run') or '(none)')}",
            f"- Session: {_md_escape_line(record.get('session') or '(none)')}",
            f"- Worker: {_md_escape_line(record.get('worker') or '(none)')}",
            f"- Route: {_md_escape_line(record.get('route') or '(none)')}",
            f"- Tool: {_md_escape_line(record.get('tool') or '(none)')}",
        ]
        facts = list(record.get("observed_facts") or ())
        if facts:
            lines.append("- Observed facts:")
            lines.extend(f"  - {_md_escape_line(fact)}" for fact in facts[:12])
        ids = list(record.get("evidence_ids") or ())
        if ids:
            lines.append("- Cited evidence: "
                         + ", ".join(f"`{_md_escape_line(i)}`"
                                     for i in ids[:12]))
        hyps = list(record.get("hypotheses") or ())
        if hyps:
            lines.append("- Hypotheses:")
            lines.extend(f"  - {_md_escape_line(h)}" for h in hyps[:8])
        missing = list(record.get("missing_info") or ())
        if missing:
            lines.append("- Missing information:")
            lines.extend(f"  - {_md_escape_line(m)}" for m in missing[:8])
        next_check = str(record.get("next_read_only_check") or "")
        if next_check:
            lines.append(
                f"- Next safe read-only check: {_md_escape_line(next_check)}")
        timeline = list(record.get("timeline") or ())
        if timeline:
            lines.append("- Bounded timeline:")
            lines.append("```text")
            for item in timeline[:20]:
                if isinstance(item, dict):
                    lines.append(_md_escape_line(
                        f"{item.get('id', '')} "
                        f"{item.get('kind', '')} "
                        f"{item.get('failure_class', '')}".strip()))
            lines.append("```")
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


def generate_debug_report(
        root: Path | None, cfg=None, *, run_id: str = "last",
        client=None, use_model: bool = False,
        hosted_consent: bool = False, preview_token: str | None = None,
        max_cost: float | None = None) -> DebugReport:
    """Collect a packet and synthesize the report.

    WP-9805A: local-only by default (0 model calls, 0 network calls). Model
    synthesis requires explicit `use_model=True` plus a one-use hosted consent
    preview token and finite max-cost cap; otherwise the deterministic report
    is returned and no model client is constructed.
    """
    packet = collect_debug_packet(root, cfg, run_id=run_id)
    if not use_model:
        return synthesize_debug_report(packet, client=None, cfg=cfg,
                                       use_model=False)
    if not (hosted_consent and preview_token):
        return synthesize_debug_report(packet, client=None, cfg=cfg,
                                       use_model=False)
    return synthesize_debug_report(
        packet, client=client, cfg=cfg, use_model=True,
        hosted_consent=True, preview_token=preview_token,
        max_cost=max_cost, consent_root=root)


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
    packet_doc = asdict(report.packet)
    # Shareable JSON keeps metadata/counts but never raw prompts or plan/task
    # prose (strict redaction boundary for bug reports).
    plan_doc = packet_doc.get("plan_progress")
    if isinstance(plan_doc, dict):
        plan_doc = dict(plan_doc)
        plan_doc["samples"] = []
        plan_doc["titles"] = []
        packet_doc["plan_progress"] = plan_doc
    sessions_doc = packet_doc.get("recent_sessions")
    if isinstance(sessions_doc, (list, tuple)):
        cleaned_sessions = []
        for row in sessions_doc:
            if not isinstance(row, dict):
                continue
            cleaned = dict(row)
            cleaned["task"] = ""
            cleaned["summary"] = ""
            cleaned_sessions.append(cleaned)
        packet_doc["recent_sessions"] = cleaned_sessions
    data = {
        "schema": report.schema,
        "packet": packet_doc,
        "markdown": report.markdown,
        "findings": [asdict(finding) for finding in report.findings],
        "model_used": report.model_used,
        "model_status": report.model_status,
        "model_fallback_reason": report.model_fallback_reason,
        "redaction_stats": stats,
        "diagnostic_record": report.packet.diagnostic_record or {},
    }
    cleaned = _redacted_payload(data, stats)
    cleaned["redaction_stats"] = stats
    return cleaned


# =====================================================================
# WP-9805A: shared structured DiagnosticRecord, recovery, redaction gate
# and gated hosted diagnostic assistance.
# =====================================================================

DIAGNOSTIC_SCHEMA = "pedacito.diagnostic-record/1"
HOSTED_ASSIST_SCHEMA = "pedacito.hosted-assist-preview/1"

FAILURE_CLASSES = (
    "setup_hardware",
    "provider_network",
    "model_output",
    "policy_refusal",
    "budget",
    "project_test_failure",
    "extension",
    "suspected_pedacito_defect",
    "unknown",
)

_MAX_TIMELINE = 40
_MAX_CHECKS = 12
_CLASS_ORDER = {name: idx for idx, name in enumerate(FAILURE_CLASSES)}


class DiagnosticRecord(dict):
    """JSON-serializable structured diagnostic record with attribute access."""

    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc

    def to_dict(self) -> dict[str, Any]:
        return dict(self)

    as_dict = to_dict


_TIMELINE_SAFE_FIELDS = tuple(k for k in dict.fromkeys((
    *_SCALAR_FIELDS,
    *_TIMELINE_FIELDS,
    "worker", "role", "agent", "profile", "active_profile", "route",
    "router_route", "router_model", "provider", "model", "tool", "tool_name",
    "session_id", "run_id", "retry", "retries", "retry_count", "attempt",
    "attempt_id", "selected_loop", "status_code", "http_status", "status",
    "error_code", "kind_label", "protocol", "decision", "allowed", "denied",
    "refused", "blocked", "retryable", "rate_limited", "hard_quota",
)) if k not in ("reason", "rationale", "directive"))

_WRITE_KINDS = frozenset({
    "payload_cut", "payload_continuation", "incremental_edit",
    "incremental_partial", "write_chunk_salvaged", "edit_staged", "recovery",
})

_SETUP_KINDS = frozenset({
    "setup_hardware", "setup_error", "setup_failed", "hardware_error",
    "vram_error", "vram_mismatch", "model_load_error", "load_error",
    "server_load_failed", "oom", "out_of_memory", "gpu_error",
    "insufficient_vram",
})
_PROVIDER_KINDS = frozenset({
    "provider_error", "provider_network", "network_error",
    "server_unreachable", "rate_limit", "rate_limited", "connection_error",
    "transport_error", "invalid_credentials", "auth_error", "timeout",
    "request_timeout", "llm_http_error", "http_error", "auth_failure",
    "provider_auth_error", "provider_timeout",
})
_MODEL_OUTPUT_KINDS = frozenset({
    "schema_error", "stream_protocol_error", "truncated_turn",
    "answer_truncated", "reasoning_only", "api_hallucination",
    "format_error", "model_output_error", "tool_format_failure",
    "tool_format_error",
})
_POLICY_KINDS = frozenset({
    "guard_refusal", "permission_decision", "permission_denied",
    "permission_refusal", "policy_refusal", "policy_error",
    "model_policy_error", "modelpolicyerror", "test_tamper_refused",
    "cutover_blocked", "blocked_cutover", "approval_denied",
})
_BUDGET_KINDS = frozenset({
    "budget_stop", "task_budget", "run_budget", "cost_pause",
    "budget_exhausted", "stale_pricing", "pricing_stale",
})
_TEST_KINDS = frozenset({
    "test_regression", "project_test_failure", "test_failed",
    "pytest_failed", "test_failure",
})
_EXTENSION_KINDS = frozenset({
    "extension_error", "extension_failed", "extension_failure",
    "extension_load_failed", "plugin_error", "plugin_failed", "mcp_error",
    "skill_error",
})
_DEFECT_KINDS = frozenset({
    "harness_error", "internal_error", "pedacito_defect", "pedacito_error",
    "invariant_violation", "unexpected_exception", "crash", "panic",
    "repair_collapse", "write_interrupted", "interrupted_write",
    "partial_write", "interrupted_writes", "roles_derive_config_hijack",
    "roles_derive_config_hijacked",
})

_SETUP_CODES = frozenset({
    "setup_hardware", "setup_error", "hardware_error", "hardware_unavailable",
    "vram_mismatch", "vram_insufficient", "insufficient_vram",
    "out_of_memory", "oom", "model_load_failed", "load_failed",
    "no_model_server", "insufficient_disk", "disk_full", "gpu_unavailable",
})
_PROVIDER_CODES = frozenset({
    "provider_network", "provider_error", "network_error",
    "connection_error", "connection_refused", "dns_error",
    "server_unreachable", "rate_limit", "rate_limited", "invalid_credentials",
    "auth_error", "unauthorized", "forbidden", "request_timeout",
    "provider_timeout", "http_401", "http_403", "http_429", "http_5xx",
})
_MODEL_OUTPUT_CODES = frozenset({
    "model_output", "schema_rejection", "format_error", "malformed_output",
    "tool_format_error", "tool_format_failure", "malformed", "truncation",
    "truncated", "context_overflow", "finish_length", "prose_repetition",
    "tool_calls_text", "xml_tool_call", "arguments_wrapper",
    "malformed_json_tool_call", "code_prose", "protocol_reminder_limit",
})
_POLICY_CODES = frozenset({
    "permission_denied", "permission_denial", "policy_denied",
    "policy_refusal", "policy_error", "model_policy_error",
    "modelpolicyerror", "blocked_cutover", "cutover_blocked",
    "approval_denied", "denied_by_policy", "guard_refusal",
    "test_tampering", "single_file_ratchet",
})
_BUDGET_CODES = frozenset({
    "budget", "budget_stop", "budget_exhausted", "max_cost", "max_tokens",
    "max_steps", "max_minutes", "max_total_model_calls", "max_task_seconds",
    "max_task_completion_tokens", "run_deadline", "stale_pricing",
    "unknown_pricing", "pricing_stale", "quota_exhausted",
})
_TEST_CODES = frozenset({
    "test_regression", "test_failed", "project_test_failure", "pytest_failed",
    "genuine_assertion",
})
_EXTENSION_CODES = frozenset({
    "extension_error", "extension_failed", "plugin_error", "plugin_failed",
    "mcp_error", "skill_error",
})
_DEFECT_CODES = frozenset({
    "internal_error", "harness_error", "invariant_violation",
    "unexpected_exception", "pedacito_defect", "interrupted_write",
    "interrupted_writes", "partial_write", "write_interrupted",
    "repair_collapse", "roles_derive_config_hijack",
    "roles_derive_config_hijacked",
})

_PROVIDER_STATUSES = frozenset({
    401, 403, 404, 408, 409, 425, 429, 500, 502, 503, 504, 529,
})
_BUDGET_STATUSES = frozenset({402})

_FAIL_STATUS_WORDS = frozenset({
    "error", "failed", "failure", "denied", "refused", "blocked",
    "invalid", "unauthorized", "forbidden", "timeout", "timed_out",
    "unavailable", "exhausted", "exceeded", "stale", "mismatch",
})

_CLASS_HYPOTHESES: dict[str, tuple[str, ...]] = {
    "setup_hardware": (
        "Local setup/hardware cannot load or hold the selected model.",
        "VRAM, disk, runtime installation or model-server loading failed.",
    ),
    "provider_network": (
        "The model/provider endpoint was unreachable, timed out, rejected "
        "credentials, or rate-limited the request.",
    ),
    "model_output": (
        "The model returned malformed, truncated or schema-invalid output "
        "or a bad tool format.",
    ),
    "policy_refusal": (
        "A policy, permission or safety guard refused the action.",
    ),
    "budget": (
        "A configured budget or cost/token/time limit stopped the run.",
    ),
    "project_test_failure": (
        "The project's own tests or verification checks failed.",
    ),
    "extension": (
        "An installed extension/plugin/MCP/skill surface failed.",
    ),
    "suspected_pedacito_defect": (
        "A structured internal harness error or interrupted write suggests "
        "a possible Pedacito defect.",
    ),
    "unknown": (
        "Structured evidence is insufficient to classify the failure; "
        "free-form prose is intentionally never classified.",
    ),
}

_CLASS_NEXT_CHECK_DESC = {
    "setup_hardware": (
        "Run the local read-only doctor checks and compare model size with "
        "available VRAM/disk before changing settings."),
    "provider_network": (
        "Run the local read-only doctor/autopsy record to confirm endpoint "
        "reachability and credential status; do not retry blindly."),
    "model_output": (
        "Inspect the cited typed event and re-run the deterministic replay "
        "or parser check locally."),
    "policy_refusal": (
        "Read the cited policy/permission event and review the requested "
        "action against the local permission policy."),
    "budget": (
        "Read the configured budget counters and cited budget event before "
        "raising any limit."),
    "project_test_failure": (
        "Run the failing project test scope read-only to reproduce the "
        "regression."),
    "extension": (
        "Inspect the extension/plugin/MCP/skill status locally and disable "
        "only that extension if needed."),
    "suspected_pedacito_defect": (
        "Run the local doctor diagnostics and preserve the redacted debug "
        "report for reproduction; avoid mutating project files."),
    "unknown": (
        "Run the local read-only doctor/autopsy record; do not infer a cause "
        "from prose."),
}


def _norm_token(value: Any) -> str:
    text = str(value or "").strip().lower()
    if not text or len(text) > 80:
        return ""
    return re.sub(r"[\s\-]+", "_", text)


def _int_status(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


def _match_token(value: Any, mapping: dict[str, str]) -> str:
    norm = _norm_token(value)
    if not norm:
        return ""
    if norm in mapping:
        return mapping[norm]
    for token, cls in mapping.items():
        if norm.startswith(token + ":") or norm.startswith(token + "("):
            return cls
    return ""


_STOP_TOKEN_CLASSES = {
    **{k: "setup_hardware" for k in _SETUP_CODES},
    **{k: "provider_network" for k in _PROVIDER_CODES},
    **{k: "model_output" for k in _MODEL_OUTPUT_CODES},
    **{k: "policy_refusal" for k in _POLICY_CODES},
    **{k: "budget" for k in _BUDGET_CODES},
    **{k: "project_test_failure" for k in _TEST_CODES},
    **{k: "extension" for k in _EXTENSION_CODES},
    **{k: "suspected_pedacito_defect" for k in _DEFECT_CODES},
    "max_steps": "budget",
    "max_minutes": "budget",
}


def _event_failure_classes(ev: dict) -> list[str]:
    """Structured-only failure classes supported by one typed event.

    Reads only typed enum/flag/code fields; message/prose/prompt/output
    fields are never inspected.
    """
    if not isinstance(ev, dict):
        return []
    kind = _norm_token(ev.get("kind"))
    code = _norm_token(
        ev.get("error_code") or ev.get("code") or ev.get("obs_code")
        or ev.get("reason_code") or "")
    gate = _norm_token(ev.get("gate"))
    decision = _norm_token(ev.get("decision"))
    reason = _norm_token(ev.get("reason"))
    finish = _norm_token(ev.get("finish"))
    stage = _norm_token(ev.get("stage") or ev.get("phase"))
    status_word = _norm_token(ev.get("status") or ev.get("state"))
    stop = _norm_token(ev.get("stop_reason"))
    action = _norm_token(ev.get("action") or ev.get("tool")
                         or ev.get("tool_name"))
    error_code = _norm_token(ev.get("error_code"))
    obs = _norm_token(ev.get("obs_code"))
    status = _int_status(ev.get("status_code"))
    if status is None:
        status = _int_status(ev.get("http_status"))
    failed_flag = (
        ev.get("ok") is False or ev.get("failed") is True
        or ev.get("rejected") is True or ev.get("denied") is True
        or ev.get("refused") is True or ev.get("blocked") is True
        or ev.get("error") is True
        or status_word in _FAIL_STATUS_WORDS
    )
    out: list[str] = []

    def add(cls: str) -> None:
        if cls and cls not in out:
            out.append(cls)

    explicit_class = _norm_token(
        ev.get("failure_class") or ev.get("failure_category"))
    if explicit_class in FAILURE_CLASSES and explicit_class != "unknown":
        add(explicit_class)
    if kind in _EXTENSION_KINDS or kind.startswith(
            ("extension_", "plugin_", "mcp_", "skill_")) \
            or code in _EXTENSION_CODES or error_code in _EXTENSION_CODES:
        add("extension")
    if kind in _SETUP_KINDS or code in _SETUP_CODES \
            or error_code in _SETUP_CODES:
        add("setup_hardware")
    success_codes = ("", "0", "ok", "success", "done", "none", "completed",
                     "allowed", "pass", "passed")
    if (action == "setup" or stage in ("setup", "hardware", "load")) \
            and (failed_flag or (code and code not in success_codes)
                 or (error_code and error_code not in success_codes)):
        add("setup_hardware")
    if kind in _POLICY_KINDS:
        if kind == "permission_decision":
            if decision in ("deny", "denied", "blocked", "refuse", "refused"):
                add("policy_refusal")
        else:
            add("policy_refusal")
    if code in _POLICY_CODES or error_code in _POLICY_CODES:
        add("policy_refusal")
    if kind == "gate_error" and (gate == "policy" or obs == "permission_denial"):
        add("policy_refusal")
    if kind in ("step", "tool_result") and obs == "permission_denial":
        add("policy_refusal")
    if kind in ("step", "tool_result") and (
            ev.get("format_error") is True or ev.get("schema_error") is True
            or ev.get("tool_format_error") is True
            or _norm_token(ev.get("tool_format")) in (
                "error", "invalid", "malformed", "failed", "failure")):
        add("model_output")
    error_type = _norm_token(ev.get("error_type") or ev.get("error_kind")
                             or ev.get("failure_kind"))
    if error_type in ("vram", "oom", "hardware", "load_failed",
                      "setup", "disk_full"):
        add("setup_hardware")
    if error_type in ("auth", "authentication", "credentials",
                      "invalid_credentials", "unauthorized", "forbidden",
                      "rate_limit", "network", "timeout", "connection",
                      "connection_error", "http_error", "server_error"):
        add("provider_network")
    if error_type in ("policy", "permission", "permission_denied",
                      "refusal", "denied", "model_policy_error",
                      "modelpolicyerror", "modelpolicy"):
        add("policy_refusal")
    if error_type in ("budget", "max_cost", "max_tokens", "quota"):
        add("budget")
    if error_type in ("schema", "format", "malformed", "truncated",
                      "tool_format", "model_output"):
        add("model_output")
    if error_type in ("extension", "plugin", "mcp", "skill"):
        add("extension")
    if error_type in ("test", "tests", "assertion", "regression"):
        add("project_test_failure")
    if error_type in ("internal", "internal_error", "harness",
                      "harness_error", "interrupted_write",
                      "roles_derive_config_hijack",
                      "roles_derive_config_hijacked"):
        add("suspected_pedacito_defect")
    if kind in _BUDGET_KINDS or code in _BUDGET_CODES \
            or error_code in _BUDGET_CODES:
        add("budget")
    if kind == "llm_error" and code in _BUDGET_CODES:
        add("budget")
    if kind == "timeout" and code in _BUDGET_CODES:
        add("budget")
    if kind == "timeout" and "deadline" in _norm_token(ev.get("reason_code")):
        add("budget")
    if status in _BUDGET_STATUSES or ev.get("hard_quota") is True:
        add("budget")
    if status in _PROVIDER_STATUSES or ev.get("rate_limited") is True \
            or ev.get("retryable") is True and kind in _PROVIDER_KINDS:
        add("provider_network")
    if kind in _PROVIDER_KINDS or code in _PROVIDER_CODES \
            or error_code in _PROVIDER_CODES:
        add("provider_network")
    if kind == "timeout":
        add("provider_network")
    if kind == "llm_error" and (
            code in _MODEL_OUTPUT_CODES or status in _PROVIDER_STATUSES
            or ev.get("retryable") is True
            or _norm_token(ev.get("error_type")) in (
                "network", "timeout", "auth", "rate_limit",
                "connection_error")):
        if code in _MODEL_OUTPUT_CODES:
            add("model_output")
        else:
            add("provider_network")
    if kind == "llm_error" and code and code not in _BUDGET_CODES \
            and code not in _MODEL_OUTPUT_CODES \
            and code not in _PROVIDER_CODES and status is None \
            and ev.get("error_type") is None:
        # Unknown typed llm_error code stays unknown (no prose inference).
        pass
    if kind in _MODEL_OUTPUT_KINDS or kind == "schema_error" \
            or code in _MODEL_OUTPUT_CODES or error_code in _MODEL_OUTPUT_CODES:
        add("model_output")
    if kind == "step_rejected" and reason in ("malformed", "malformed_json"):
        add("model_output")
    if kind in ("step", "tool_result") and obs in (
            "schema_rejection", "format_error", "truncation", "malformed"):
        add("model_output")
    if kind == "gate_error" and gate in (
            "syntax", "schema", "format", "static"):
        add("model_output")
    if kind == "finish" and finish in ("length", "malformed", "schema_error"):
        add("model_output")
    if kind == "verify" and int(ev.get("errors") or 0) > 0:
        found = set(ev.get("kinds") or [])
        if "test" in found or "tests" in found:
            add("project_test_failure")
        elif found & {"unread", "syntax", "schema", "format"}:
            add("model_output")
    if kind == "test_result":
        if ev.get("stopped") == "timeout":
            add("project_test_failure")
        elif ev.get("ok") is False and not ev.get("stopped"):
            add("project_test_failure")
    if kind == "test_classified":
        label = _norm_token(ev.get("kind_label") or ev.get("category"))
        if label in ("flake", "genuine", "assertion", "regression"):
            add("project_test_failure")
    if kind in _TEST_KINDS or code in _TEST_CODES or error_code in _TEST_CODES:
        add("project_test_failure")
    if kind == "gate_error" and gate in ("test", "tests"):
        add("project_test_failure")
    if kind in _DEFECT_KINDS or code in _DEFECT_CODES \
            or error_code in _DEFECT_CODES:
        add("suspected_pedacito_defect")
    if kind == "gate_error" and gate == "harness":
        add("suspected_pedacito_defect")
    if kind == "incremental_partial" and (
            ev.get("interrupted") is True
            or _norm_token(ev.get("stop_reason")) in (
                "interrupted", "interrupted_write", "partial_write",
                "write_interrupted")):
        add("suspected_pedacito_defect")
    if stop:
        cls = _match_token(stop, _STOP_TOKEN_CLASSES)
        if cls:
            add(cls)
    if kind == "finish" or kind in ("exit", "run_end", "session_cancelled",
                                     "run_cancelled"):
        for token in (stop, code, error_code):
            cls = _match_token(token, _STOP_TOKEN_CLASSES)
            if cls:
                add(cls)
    if kind in ("session_start", "run_start", "step", "call", "answer",
                "finish", "exit", "run_end"):
        for token in (stop, code, error_code):
            if cls := _match_token(token, _CAPTURE_DOCTOR_CODES):
                add(cls)
    return out


_CAPTURE_DOCTOR_CODES = {
    **{k: "setup_hardware" for k in _SETUP_CODES},
    **{k: "provider_network" for k in _PROVIDER_CODES},
    **{k: "model_output" for k in _MODEL_OUTPUT_CODES},
    **{k: "policy_refusal" for k in _POLICY_CODES},
    **{k: "budget" for k in _BUDGET_CODES},
    **{k: "project_test_failure" for k in _TEST_CODES},
    **{k: "extension" for k in _EXTENSION_CODES},
    **{k: "suspected_pedacito_defect" for k in _DEFECT_CODES},
}


def _doctor_finding_class(finding: dict) -> str:
    explicit = _norm_token(finding.get("failure_class"))
    if explicit in FAILURE_CLASSES and explicit != "unknown":
        return explicit
    check = str(finding.get("check") or "")
    fid = str(finding.get("id") or "")
    low = check.lower()
    if check == "vram_fit":
        return "setup_hardware"
    if check == "setup_recommendation":
        if fid in ("setup:no-server", "setup:disk", "setup:practice"):
            return "setup_hardware"
        return "unknown"
    if check == "server_reachability":
        return "provider_network"
    if check in ("chat_templates", "reasoning_parsers"):
        return "model_output"
    if check == "profile_safety":
        return "policy_refusal"
    if check == "model_cards":
        return "setup_hardware" if fid.startswith("card:") else "unknown"
    if any(tok in low for tok in ("pricing", "cost", "budget")):
        return "budget"
    if any(tok in low for tok in ("hardware", "vram", "disk", "setup")):
        return "setup_hardware"
    if any(tok in low for tok in ("network", "server", "provider")):
        return "provider_network"
    if any(tok in low for tok in ("template", "parser", "output")):
        return "model_output"
    if any(tok in low for tok in ("policy", "permission", "safety")):
        return "policy_refusal"
    if any(tok in low for tok in ("extension", "plugin", "mcp", "skill")):
        return "extension"
    if "test" in low:
        return "project_test_failure"
    return "unknown"


def _dict_failure_classes(name: str, obj: Any) -> list[str]:
    if not isinstance(obj, dict):
        return []
    out: list[str] = []

    def add(cls: str) -> None:
        if cls not in out:
            out.append(cls)

    status = _int_status(obj.get("status_code"))
    if status is None:
        status = _int_status(obj.get("http_status"))
    code = _norm_token(
        obj.get("error_code") or obj.get("code") or obj.get("reason_code")
        or obj.get("status") or obj.get("state") or "")
    kind = _norm_token(obj.get("kind") or obj.get("type") or name)
    status_word = _norm_token(obj.get("status") or obj.get("state"))
    decision = _norm_token(obj.get("decision"))
    failed = (
        obj.get("ok") is False or obj.get("failed") is True
        or obj.get("denied") is True or obj.get("refused") is True
        or obj.get("blocked") is True or obj.get("exhausted") is True
        or obj.get("exceeded") is True
        or status_word in _FAIL_STATUS_WORDS
    )
    if name == "policy" or "policy" in kind or "permission" in kind:
        if decision in ("deny", "denied", "refused", "blocked") \
                or obj.get("allowed") is False or obj.get("denied") is True \
                or obj.get("refusal") is True or obj.get("policy_denied") is True \
                or code in _POLICY_CODES or failed:
            add("policy_refusal")
    if status in _PROVIDER_STATUSES or obj.get("rate_limited") is True:
        add("provider_network")
    if status in _BUDGET_STATUSES or obj.get("hard_quota") is True:
        add("budget")
    if status is not None and status >= 500 and status not in _PROVIDER_STATUSES:
        add("provider_network")
    if name == "budget" or "budget" in kind or "cost" in kind:
        if failed or code in _BUDGET_CODES or obj.get("limit_reached") is True:
            add("budget")
    if name in ("http", "provider", "network") or kind in _PROVIDER_KINDS:
        if status in _PROVIDER_STATUSES or failed or code in _PROVIDER_CODES:
            add("provider_network")
    if name in ("tool", "model_output", "model") or kind in _MODEL_OUTPUT_KINDS:
        if code in _MODEL_OUTPUT_CODES or obj.get("schema_error") is True \
                or obj.get("format_error") is True \
                or obj.get("malformed") is True \
                or obj.get("truncated") is True or failed:
            add("model_output")
    if name in ("test", "tests", "project_test") or "test" in kind:
        if failed or code in _TEST_CODES or obj.get("regressed") is True:
            add("project_test_failure")
    if name == "extension" or "extension" in kind or "plugin" in kind \
            or "mcp" in kind:
        if failed or code in _EXTENSION_CODES or obj.get("status") in (
                "error", "failed", "unavailable"):
            add("extension")
    if name in ("setup", "hardware") or "hardware" in kind or "setup" in kind:
        if failed or code in _SETUP_CODES or obj.get("vram_ok") is False \
                or obj.get("model_fits") is False:
            add("setup_hardware")
    for token in (code, _norm_token(obj.get("stop_reason"))):
        cls = _match_token(token, _STOP_TOKEN_CLASSES)
        if cls:
            add(cls)
    if obj.get("internal_error") is True or code in _DEFECT_CODES:
        add("suspected_pedacito_defect")
    return out


def _event_is_retry(ev: dict) -> bool:
    kind = _norm_token(ev.get("kind"))
    if kind in ("retry", "retrying", "recovery"):
        return True
    if ev.get("retry") is True or ev.get("retried") is True:
        return True
    for key in ("retry_count", "attempt", "attempt_id"):
        try:
            if int(ev.get(key) or 0) > 1:
                return True
        except (TypeError, ValueError):
            pass
    if ev.get("retryable") is True:
        return True
    return False


def _event_terminal_seen(evs: list[dict]) -> bool:
    return any(isinstance(ev, dict)
               and str(ev.get("kind") or "") in TERMINAL_KINDS
               for ev in evs)


def _event_clean_terminal(evs: list[dict]) -> bool:
    for ev in evs:
        if not isinstance(ev, dict):
            continue
        kind = str(ev.get("kind") or "")
        outcome = str(ev.get("outcome") or "").strip().lower()
        if outcome == "done" and ev.get("ok") is not False \
                and not ev.get("error") and not ev.get("failed"):
            return True
        if kind in ("finish", "prompt_finished") and ev.get("ok") is True:
            if not ev.get("incomplete") and not ev.get("error"):
                return True
        if kind == "run_end":
            code = ev.get("code")
            if (code is None or code == 0) and not ev.get("error") \
                    and not ev.get("cancelled"):
                return True
        if kind == "exit" and ev.get("ok") is True \
                and int(ev.get("code") or 0) == 0:
            return True
        if kind == "exit" and ev.get("ok") is not False \
                and ev.get("code") == 0:
            return True
    return False


def _timeline_item(ev: dict, position: int, run_key: str) -> dict[str, Any]:
    seq = ev.get("seq")
    seq_val = int(seq) if isinstance(seq, int) and seq > 0 else position + 1
    classes = _event_failure_classes(ev)
    item: dict[str, Any] = {
        "id": safety.redact(f"{run_key}:{seq_val}")[:200],
        "seq": seq_val,
        "t": _clean_scalar(ev.get("t")),
        "kind": str(ev.get("kind") or "")[:60],
        "category": typed_category(ev),
        "failure_class": classes[0] if classes else "unknown",
    }
    for key in _TIMELINE_SAFE_FIELDS:
        if key in ev:
            value = _clean_scalar(ev[key])
            if isinstance(value, (list, dict)):
                continue
            item[key] = value
    return item


def _event_evidence_id(ev: dict, position: int, run_key: str) -> str:
    seq = ev.get("seq")
    seq_val = int(seq) if isinstance(seq, int) and seq > 0 else position + 1
    return safety.redact(f"{run_key}:{seq_val}")[:200]


def _collect_failure_signals(
        events: list[dict] | None = None, *,
        doctor_findings: list[dict] | None = None,
        signals: dict[str, Any] | None = None,
        **signal_kwargs: Any) -> list[dict[str, Any]]:
    evs = [ev for ev in (events or []) if isinstance(ev, dict)]
    found: list[dict[str, Any]] = []

    def add(sig: dict[str, Any]) -> None:
        if (sig.get("failure_class") in FAILURE_CLASSES
                and sig.get("failure_class") != "unknown"):
            found.append(sig)

    run_key = "run"
    for ev in evs:
        if ev.get("session_id"):
            run_key = str(ev.get("session_id"))
            break
    for pos, ev in enumerate(evs):
        classes = _event_failure_classes(ev)
        if not classes:
            continue
        seq = ev.get("seq")
        seq_val = int(seq) if isinstance(seq, int) and seq > 0 else pos + 1
        detail = {}
        for key in ("kind", "gate", "decision", "gate", "code", "obs_code",
                    "reason_code", "error_code", "status_code", "http_status",
                    "stop_reason", "finish", "timeout_s", "errors", "gate",
                    "kinds", "protocol", "action", "tool", "worker", "role",
                    "profile", "router_route", "router_model", "provider",
                    "model", "stage", "phase"):
            if key in ev and key not in detail:
                detail[key] = _clean_scalar(ev[key])
        add({
            "failure_class": classes[0],
            "classes": classes,
            "source": "event",
            "seq": seq_val,
            "position": pos,
            "evidence_id": _event_evidence_id(ev, pos, run_key),
            "kind": str(ev.get("kind") or ""),
            "fields": detail,
        })
    for finding in doctor_findings or []:
        if not isinstance(finding, dict):
            continue
        cls = _doctor_finding_class(finding)
        if cls not in FAILURE_CLASSES:
            continue
        fid = str(finding.get("id") or "")
        add({
            "failure_class": cls,
            "classes": [cls],
            "source": "doctor",
            "seq": 1_000_000,
            "position": 0,
            "evidence_id": safety.redact(f"doctor:{fid}")[:200],
            "kind": "doctor",
            "fields": {
                "check": str(finding.get("check") or "")[:80],
                "severity": str(finding.get("severity") or "")[:40],
                "id": fid[:120],
            },
        })
    named = dict(signals or {})
    named.update(signal_kwargs)
    if "doctor_report" in named:
        rep = named.pop("doctor_report")
        if isinstance(rep, dict):
            for finding in rep.get("findings") or []:
                if not isinstance(finding, dict):
                    continue
                cls = _doctor_finding_class(finding)
                if cls in FAILURE_CLASSES:
                    add({
                        "failure_class": cls,
                        "classes": [cls],
                        "source": "doctor",
                        "seq": 1_000_000,
                        "position": 0,
                        "evidence_id": safety.redact(
                            "doctor:" + str(finding.get("id") or ""))[:200],
                        "kind": "doctor",
                        "fields": {
                            "check": str(finding.get("check") or "")[:80],
                            "severity": str(finding.get("severity") or "")[:40],
                        },
                    })
    if "failure_class" in named:
        explicit = str(named.pop("failure_class") or "")
        if explicit in FAILURE_CLASSES and explicit != "unknown":
            add({
                "failure_class": explicit,
                "classes": [explicit],
                "source": "structured_signal",
                "seq": 0,
                "position": 0,
                "evidence_id": "signal:failure_class",
                "kind": "structured",
                "fields": {"failure_class": explicit},
            })
    for key in ("http_status", "status_code"):
        if key in named:
            value = named.pop(key)
            st = _int_status(value)
            if st in _BUDGET_STATUSES:
                cls = "budget"
            elif st == 507:
                cls = "setup_hardware"
            elif st in _PROVIDER_STATUSES or (st is not None and st >= 500):
                cls = "provider_network"
            elif st in (400, 422):
                cls = "model_output"
            else:
                cls = ""
            if cls:
                add({
                    "failure_class": cls,
                    "classes": [cls],
                    "source": "structured_signal",
                    "seq": 0,
                    "position": 0,
                    "evidence_id": f"signal:{key}={st}",
                    "kind": "http",
                    "fields": {key: st},
                })
    for key in ("error_code", "code", "reason_code", "obs_code", "kind",
                "stop_reason"):
        if key in named:
            value = named.pop(key)
            cls = _match_token(value, _STOP_TOKEN_CLASSES)
            if cls:
                add({
                    "failure_class": cls,
                    "classes": [cls],
                    "source": "structured_signal",
                    "seq": 0,
                    "position": 0,
                    "evidence_id": f"signal:{key}={_norm_token(value)}",
                    "kind": "structured",
                    "fields": {key: _clean_scalar(value)},
                })
    for key, value in list(named.items()):
        if not isinstance(value, dict):
            continue
        classes = _dict_failure_classes(key, value)
        if not classes:
            continue
        add({
            "failure_class": classes[0],
            "classes": classes,
            "source": "structured_signal",
            "seq": 0,
            "position": 0,
            "evidence_id": f"signal:{key}",
            "kind": key,
            "fields": {
                k: _clean_scalar(value[k])
                for k in ("status_code", "http_status", "code", "error_code",
                          "reason_code", "decision", "kind", "status")
                if k in value
            },
        })
    found.sort(key=lambda s: (
        int(s.get("seq") or 0),
        _CLASS_ORDER.get(s.get("failure_class"), 99),
        str(s.get("evidence_id") or "")))
    return found


def classify_failure(events: list[dict] | None = None, *,
                     doctor_findings: list[dict] | None = None,
                     **signals: Any) -> str:
    """Structured-only failure classifier returning one of FAILURE_CLASSES.

    Never inspects whole-document prose, prompts, messages or log text.
    """
    if isinstance(events, dict):
        if "kind" in events or "status_code" in events \
                or "http_status" in events:
            events = [events]
        elif "findings" in events or "checks" in events or "summary" in events:
            doctor_findings = events.get("findings")
            events = None
        else:
            events = [events]
    found = _collect_failure_signals(
        events, doctor_findings=doctor_findings, **signals)
    return found[0]["failure_class"] if found else "unknown"


def classify_structured(events: list[dict] | None = None, *,
                        doctor_findings: list[dict] | None = None,
                        **signals: Any) -> str:
    """Alias of `classify_failure`."""
    return classify_failure(events, doctor_findings=doctor_findings, **signals)


def _build_observed_facts(
        signals: list[dict[str, Any]], events: list[dict],
        doctor_findings: list[dict], *, run_key: str,
        healthy: bool) -> tuple[list[str], list[str]]:
    facts: list[str] = []
    ids: list[str] = []
    for sig in signals[:_MAX_CHECKS]:
        eid = str(sig.get("evidence_id") or "")
        if eid and eid not in ids:
            ids.append(eid)
        fields = sig.get("fields") or {}
        bits = [f"{k}={fields[k]}" for k in sorted(fields)
                if fields.get(k) not in (None, "")]
        detail = " ".join(bits[:8])
        source = sig.get("source")
        if source == "doctor":
            fact = (f"{eid}: doctor check {fields.get('check', '')} "
                    f"({fields.get('severity', '')}) -> "
                    f"{sig.get('failure_class')}")
        else:
            fact = (f"{eid}: {sig.get('kind') or 'event'} "
                    f"-> {sig.get('failure_class')}"
                    + (f" ({detail})" if detail else ""))
        if fact not in facts:
            facts.append(fact)
    for finding in doctor_findings[:8]:
        if not isinstance(finding, dict):
            continue
        fid = safety.redact(
            f"doctor:{str(finding.get('id') or '')}")[:200]
        if fid in ids:
            continue
        ids.append(fid)
        fact = (f"{fid}: check={finding.get('check', '')} "
                f"severity={finding.get('severity', '')}")
        if fact not in facts:
            facts.append(fact)
    if events:
        fact = (f"run {safety.redact(run_key)[:120]} has {len(events)} "
                f"typed event(s)")
        if fact not in facts:
            facts.append(fact)
        if _event_clean_terminal(events) and not signals:
            facts.append("terminal event reports a clean completion")
        elif not _event_terminal_seen(events):
            facts.append("no terminal event recorded")
        if _has_seq_gap(events):
            facts.append("event sequence gap recorded")
    elif healthy:
        facts.append("no structured failure signal in local checks")
    return facts, ids


def _first_failure_position(
        evs: list[dict], signals: list[dict[str, Any]]) -> int | None:
    seqs: set[int] = set()
    for sig in signals:
        if sig.get("source") == "event":
            try:
                seqs.add(int(sig.get("seq") or 0))
            except (TypeError, ValueError):
                pass
    for pos, ev in enumerate(evs):
        if not isinstance(ev, dict):
            continue
        seq = ev.get("seq")
        if isinstance(seq, int) and seq in seqs:
            return pos
    for pos, ev in enumerate(evs):
        if isinstance(ev, dict) and _event_failure_classes(ev):
            return pos
    return None


def _bounded_timeline(
        evs: list[dict], run_key: str, focus_pos: int | None = None,
        limit: int = _MAX_TIMELINE) -> list[dict[str, Any]]:
    items = [
        _timeline_item(ev, pos, run_key)
        for pos, ev in enumerate(evs) if isinstance(ev, dict)
    ]
    if len(items) <= limit:
        return items
    if focus_pos is None:
        return items[-limit:]
    start = max(0, focus_pos - max(4, limit // 3))
    end = min(len(items), start + limit)
    start = max(0, end - limit)
    return items[start:end]


def _link_timeline(
        timeline: list[dict], evs: list[dict], cfg=None,
        run_key: str = "", focus_pos: int | None = None
        ) -> dict[str, Any]:
    window = timeline[:max(1, (focus_pos + 1) if focus_pos is not None
                           else len(timeline))]

    def _pick(item_keys: tuple[str, ...]) -> str:
        for item in reversed(window):
            for key in item_keys:
                value = item.get(key)
                if value not in (None, ""):
                    return str(value)
        return ""

    selected_action = _pick(("action", "selected_loop", "mode"))
    tool = _pick(("tool", "tool_name", "action"))
    session = _pick(("session_id",))
    worker = _pick(("worker", "role", "agent", "profile", "active_profile"))
    route = _pick(("router_route", "route", "router_model", "model",
                   "provider"))
    if not worker and cfg is not None:
        worker = str(getattr(cfg, "active_profile", "") or "")
    if not route and cfg is not None:
        provider = str(getattr(cfg, "provider", "") or "")
        model = str(getattr(cfg, "model", "") or "")
        route = "/".join(x for x in (provider, model) if x)
    if not session:
        session = str(run_key or "")
    checks: list[dict[str, Any]] = []
    for item in timeline:
        if item.get("kind") in ("verify", "test_result", "test_classified",
                                "gate_error"):
            check = {"id": item.get("id"),
                     "kind": item.get("kind"),
                     "seq": item.get("seq")}
            for key in ("ok", "errors", "kinds", "stopped", "gate",
                        "kind_label", "category"):
                if key in item:
                    check[key] = item[key]
            checks.append(check)
            if len(checks) >= _MAX_CHECKS:
                break
    retry_events: list[dict[str, Any]] = []
    for pos, ev in enumerate(evs):
        if not isinstance(ev, dict) or not _event_is_retry(ev):
            continue
        seq = ev.get("seq")
        seq_val = int(seq) if isinstance(seq, int) and seq > 0 else pos + 1
        retry_events.append({
            "id": safety.redact(f"{run_key}:{seq_val}")[:200],
            "seq": seq_val,
            "kind": str(ev.get("kind") or ""),
            "signal": _clean_scalar(
                ev.get("signal") or ev.get("reason_code")
                or ev.get("code") or ""),
            "attempt": _clean_scalar(
                ev.get("attempt") or ev.get("attempt_id") or ""),
        })
        if len(retry_events) >= _MAX_CHECKS:
            break
    return {
        "selected_action": selected_action or None,
        "action": selected_action or None,
        "run": safety.redact(str(run_key or ""))[:160] or None,
        "session": safety.redact(session)[:160] or None,
        "worker": safety.redact(worker)[:120] or None,
        "route": safety.redact(route)[:160] or None,
        "tool": safety.redact(tool)[:120] or None,
        "checks": checks,
        "retries": len(retry_events),
        "retry_count": len(retry_events),
        "retry_events": retry_events,
    }


def _assemble_diagnostic_record(
        root: Path | None, run_id: str, cfg, *, events: list[dict],
        run_key: str, source_name: str,
        doctor_findings: list[dict], doctor_report: dict | None,
        signals: list[dict[str, Any]], now: float | None,
        timeline_limit: int) -> DiagnosticRecord:
    focus_pos = _first_failure_position(events, signals)
    focus_seq = None
    if focus_pos is not None and 0 <= focus_pos < len(events):
        raw_seq = events[focus_pos].get("seq")
        focus_seq = raw_seq if isinstance(raw_seq, int) else focus_pos + 1
    effective_limit = max(1, min(int(timeline_limit or _MAX_TIMELINE),
                                 _MAX_TIMELINE))
    timeline = _bounded_timeline(
        events, run_key or str(run_id or "last"), focus_pos, effective_limit)
    links = _link_timeline(timeline, events, cfg, run_key, focus_pos)
    checks = list(links.get("checks") or [])
    for finding in doctor_findings:
        if not isinstance(finding, dict) or len(checks) >= _MAX_CHECKS:
            continue
        checks.append({
            "id": safety.redact(
                "doctor:" + str(finding.get("id") or ""))[:200],
            "kind": "doctor",
            "check": str(finding.get("check") or "")[:80],
            "severity": str(finding.get("severity") or "")[:40],
            "subject": str(finding.get("subject") or "")[:120],
        })
    links["checks"] = checks
    # A selected run's own typed events decide its failure class; doctor
    # findings are supporting context (and decide only when no run log exists).
    effective_signals = [
        s for s in signals
        if not (events and s.get("source") == "doctor")
    ]
    failure_class = (effective_signals[0]["failure_class"]
                     if effective_signals else "unknown")
    has_terminal = _event_terminal_seen(events)
    clean_terminal = _event_clean_terminal(events)
    has_gap = _has_seq_gap(events)
    doctor_bad = any(
        isinstance(f, dict) and f.get("severity") in ("error", "warning")
        for f in doctor_findings)
    if effective_signals:
        healthy = False
        status = "failed"
    elif events and has_terminal and clean_terminal and not has_gap:
        healthy = True
        status = "healthy"
    elif not events and doctor_report is not None and not doctor_bad:
        healthy = True
        status = "healthy"
    else:
        healthy = False
        status = "failed" if (doctor_bad and not events) else "unknown"
    facts, evidence_ids = _build_observed_facts(
        effective_signals, events, doctor_findings, run_key=run_key,
        healthy=healthy)
    if effective_signals:
        hit = effective_signals[0].get("evidence_id")
        if hit and hit not in evidence_ids:
            evidence_ids.insert(0, hit)
    hypotheses = list(_CLASS_HYPOTHESES.get(failure_class,
                                            _CLASS_HYPOTHESES["unknown"]))
    after = (f"after {len(events)} typed event(s)" if events
             else "with no typed run events available")
    hypotheses = [f"{h} (classified {after})" for h in hypotheses]
    missing: list[str] = []
    if not events:
        missing.append("no local run event log for the selected run")
    else:
        if not has_terminal:
            missing.append("run log has no terminal event (incomplete)")
        if has_gap:
            missing.append("run event sequence has gaps (incomplete)")
    if failure_class == "unknown" and not signals:
        missing.append("no typed failure signal; free-form prose is never "
                       "classified")
    if not doctor_findings and doctor_report is None:
        missing.append("no local doctor findings were included")
    last_good = last_known_good_delta(
        root, cfg, run_key=run_key, events=events)
    preview = rollback_preview(root, cfg, last_known_good=last_good)
    if not last_good.get("available"):
        missing.append("no last-known-good config/run available for comparison")
    read_only_checks = _readonly_checks_for(failure_class)
    next_desc = _CLASS_NEXT_CHECK_DESC.get(
        failure_class, _CLASS_NEXT_CHECK_DESC["unknown"])
    next_cmd = read_only_checks[0]["command_text"] if read_only_checks else ""
    if now is not None:
        try:
            generated_at = datetime.fromtimestamp(
                float(now), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        except (OSError, OverflowError, ValueError):
            generated_at = ""
    else:
        generated_at = datetime.now(timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ")
    record = DiagnosticRecord({
        "schema": DIAGNOSTIC_SCHEMA,
        "version": 1,
        "generated_at": generated_at,
        "local_only": True,
        "model_calls": 0,
        "network_calls": 0,
        "healthy": bool(healthy),
        "status": status,
        "failure_class": failure_class,
        "classes": list(FAILURE_CLASSES),
        "summary": (
            f"{status}: {failure_class}" if failure_class != "unknown"
            else ("healthy: no structured failure signal" if healthy
                  else "unknown: no structured failure signal")),
        "selected_action": links.get("selected_action"),
        "action": links.get("action"),
        "run": links.get("run") or (
            safety.redact(str(run_id or "last")) if run_id else None),
        "run_id": safety.redact(str(run_key or run_id or "last"))[:160],
        "run_file": safety.redact(str(source_name or ""))[:160] or None,
        "session": links.get("session"),
        "worker": links.get("worker"),
        "route": links.get("route"),
        "tool": links.get("tool"),
        "checks": links.get("checks") or [],
        "retries": links.get("retries", 0),
        "retry_count": int(links.get("retry_count", 0) or 0),
        "retry_events": links.get("retry_events") or [],
        "links": {
            "selected_action": links.get("selected_action"),
            "run": links.get("run") or run_id,
            "session": links.get("session"),
            "worker": links.get("worker"),
            "route": links.get("route"),
            "tool": links.get("tool"),
            "checks": links.get("checks") or [],
            "retries": links.get("retry_events") or [],
            "first_failure_seq": focus_seq,
        },
        "timeline": timeline,
        "observed_facts": facts,
        "facts": facts,
        "evidence_ids": evidence_ids,
        "cited_evidence": list(evidence_ids),
        "hypotheses": hypotheses,
        "missing_info": missing,
        "missing": list(missing),
        "next_read_only_check": next_desc,
        "next_safe_check": next_desc,
        "next_read_only_command": next_cmd,
        "next_read_only_checks": read_only_checks,
        "recovery_checks": read_only_checks,
        "recovery": [
            str(c.get("description") or c.get("command_text") or "")
            for c in read_only_checks
        ],
        "recovery_plan": {
            "read_only_checks": read_only_checks,
            "last_known_good": last_good,
            "rollback_preview": preview,
            "requires_approval_for_mutation": True,
            "mutations_executed": False,
            "never_execute_commands_from_logs": True,
        },
        "last_known_good": last_good,
        "last_known_good_delta": last_good,
        "rollback_preview": preview,
        "incomplete": bool((not has_terminal and bool(events)) or has_gap),
        "structure_only": True,
        "prose_classified": False,
    })
    if events:
        autopsy_payload = payload(_classify_events(events, str(run_key)))
        record["category"] = autopsy_payload.get("category", "unknown")
        evidence_items = autopsy_payload.get("evidence", [])
        record["evidence"] = evidence_items
        record["evidence_lines"] = [
            render_evidence(item) for item in evidence_items
            if isinstance(item, dict)
        ]
        record["next_steps"] = autopsy_payload.get("next_steps", [])
        record["first_useful_action"] = autopsy_payload.get(
            "first_useful_action")
        record["first_useful_action_s"] = autopsy_payload.get(
            "first_useful_action_s")
        record["first_useful_action_kind"] = autopsy_payload.get(
            "first_useful_action_kind")
        record["cache_hit_measured"] = autopsy_payload.get(
            "cache_hit_measured")
        record["cache_hit_source"] = autopsy_payload.get(
            "cache_hit_source", "unknown")
    else:
        record["category"] = "unknown"
        record["evidence"] = []
        record["evidence_lines"] = []
        record["next_steps"] = list(_NEXT_STEPS["unknown"])
    return record


def build_diagnostic_record(
        root: Path | None, run_id: str = "last", cfg=None, *,
        doctor_report: dict | None = None,
        doctor_findings: list[dict] | None = None,
        events: list[dict] | None = None,
        run_key: str | None = None,
        source_name: str = "",
        timeline_limit: int = _MAX_TIMELINE,
        signals: dict[str, Any] | None = None,
        now: float | None = None,
        include_doctor: bool = False,
        **signal_kwargs: Any) -> DiagnosticRecord:
    """Build the ONE shared structured `DiagnosticRecord` (local-only).

    Strictly structured-only classification: only typed event/HTTP/tool/
    policy/budget/doctor fields are read. The default path performs zero
    model calls and zero network calls and works with no active project,
    broken config or an unreachable model.
    """
    evs: list[dict] = []
    key = str(run_key or "")
    source = str(source_name or "")
    if events is not None:
        evs = [ev for ev in events if isinstance(ev, dict)]
        if not key:
            for ev in evs:
                if ev.get("session_id"):
                    key = str(ev.get("session_id"))
                    break
    elif root is not None:
        try:
            selected = _select_run(Path(root), str(run_id or "last"))
        except (OSError, ValueError, security.SecurityError):
            selected = None
        if selected is not None:
            evs, key, src_path = selected
            source = source or src_path.name
    if not key:
        key = str(run_id or "last")
    findings: list[dict] = []
    report = doctor_report if isinstance(doctor_report, dict) else None
    if doctor_findings is not None:
        findings = [f for f in doctor_findings if isinstance(f, dict)]
    elif report is not None:
        findings = [f for f in (report.get("findings") or [])
                    if isinstance(f, dict)]
    elif include_doctor and cfg is not None:
        try:
            from . import doctor as doctor_mod
            report = doctor_mod.run_checks(cfg, now=now)
            findings = [f for f in (report.get("findings") or [])
                        if isinstance(f, dict)]
        except Exception:
            report = None
            findings = []
    sig = _collect_failure_signals(
        evs, doctor_findings=findings, signals=signals, **signal_kwargs)
    return _assemble_diagnostic_record(
        Path(root) if root is not None else None, str(run_id or "last"),
        cfg, events=evs, run_key=key, source_name=source,
        doctor_findings=findings, doctor_report=report, signals=sig,
        now=now, timeline_limit=timeline_limit)


def diagnostic_record(root: Path | None, run_id: str = "last", cfg=None,
                      **kwargs: Any) -> DiagnosticRecord:
    """Alias of `build_diagnostic_record` for surface integrations."""
    return build_diagnostic_record(root, run_id, cfg, **kwargs)


def diagnostic_record_from_doctor(
        findings: list[dict] | None, advice: dict | None = None,
        *, now: float | None = None) -> DiagnosticRecord:
    """Build the shared record from doctor findings only (pure/offline)."""
    findings = [f for f in (findings or []) if isinstance(f, dict)]
    report = {"findings": findings, "advice": advice or {}}
    sig = _collect_failure_signals(doctor_findings=findings)
    return _assemble_diagnostic_record(
        None, "doctor", None, events=[], run_key="doctor",
        source_name="doctor", doctor_findings=findings,
        doctor_report=report, signals=sig, now=now,
        timeline_limit=_MAX_TIMELINE)


def _readonly_checks_for(failure_class: str) -> list[dict[str, Any]]:
    mapping = {
        "setup_hardware": [
            (["pdc", "doctor", "--json"], "local read-only doctor report"),
            (["pdc", "models", "show"], "local profile/model listing"),
        ],
        "provider_network": [
            (["pdc", "autopsy", "--last", "--json"],
             "local typed-event autopsy"),
            (["pdc", "doctor", "--json"], "local read-only doctor report"),
        ],
        "model_output": [
            (["pdc", "autopsy", "--last", "--json"],
             "local typed-event autopsy"),
            (["pdc", "debug-report", "--local-only", "--json"],
             "local redacted debug report"),
        ],
        "policy_refusal": [
            (["pdc", "autopsy", "--last", "--json"],
             "local typed-event autopsy"),
        ],
        "budget": [
            (["pdc", "autopsy", "--last", "--json"],
             "local typed-event autopsy"),
            (["pdc", "doctor", "--json"], "local read-only doctor report"),
        ],
        "project_test_failure": [
            (["pdc", "autopsy", "--last", "--json"],
             "local typed-event autopsy"),
            (["pdc", "doctor", "--json"], "local read-only doctor report"),
        ],
        "extension": [
            (["pdc", "doctor", "--json"], "local read-only doctor report"),
            (["pdc", "autopsy", "--last", "--json"],
             "local typed-event autopsy"),
        ],
        "suspected_pedacito_defect": [
            (["pdc", "doctor", "--json"], "local read-only doctor report"),
            (["pdc", "debug-report", "--local-only"],
             "local redacted debug report"),
        ],
        "unknown": [
            (["pdc", "autopsy", "--last", "--json"],
             "local typed-event autopsy"),
            (["pdc", "doctor", "--json"], "local read-only doctor report"),
        ],
    }
    rows = mapping.get(failure_class, mapping["unknown"])
    return [
        {
            "id": f"readonly:{failure_class}:{index}",
            "description": desc,
            "command": list(argv),
            "command_text": " ".join(argv),
            "read_only": True,
            "mutates": False,
            "executes_commands_from_logs": False,
        }
        for index, (argv, desc) in enumerate(rows, 1)
    ]


# ------------------------------------------------------- testable recovery

_SECRET_KEY_HINTS = (
    "api_key", "token", "secret", "password", "passwd", "credential",
    "authorization", "cookie",
)


def _is_secret_key(key: str) -> bool:
    low = str(key or "").lower()
    return any(hint in low for hint in _SECRET_KEY_HINTS)


def _flatten_config_mapping(value: Any, prefix: str = "",
                            out: dict[str, Any] | None = None
                            ) -> dict[str, Any]:
    if out is None:
        out = {}
    if isinstance(value, dict):
        for key in sorted(value):
            k = f"{prefix}.{key}" if prefix else str(key)
            _flatten_config_mapping(value[key], k, out)
    elif isinstance(value, (list, tuple)):
        out[prefix] = list(value)[:20]
    elif isinstance(value, (str, int, float, bool)) or value is None:
        if _is_secret_key(prefix):
            out[prefix] = "<REDACTED>" if value not in (None, "") else value
        elif isinstance(value, str):
            out[prefix] = safety.scrub(value)[:240]
        else:
            out[prefix] = value
    return out


def _load_toml_keys(path: Path) -> dict[str, Any]:
    try:
        text = fileio.read_text(path)
    except Exception:
        return {}
    try:
        import tomllib
        data = tomllib.loads(text)
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    return _flatten_config_mapping(data)


def _config_backup_pairs(root: Path | None) -> list[dict[str, Any]]:
    """Project-scoped config backups only, safely contained under root.

    Global `config.USER_CONFIG` backups are deliberately never mixed into a
    project's diagnostic/DebugPacket (prevents private user-config leakage and
    prevents `apply_rollback` from ever overwriting the user's global config
    when a project root is supplied).
    """
    pairs: list[dict[str, Any]] = []
    if root is None:
        return pairs
    root_path = Path(root).expanduser()
    try:
        ped_dir = security.resolve_safe_path(root_path, ".pedacito")
    except (security.SecurityError, OSError, ValueError):
        return pairs
    if not ped_dir.is_dir():
        return pairs

    def _safe_rel(rel: str) -> Path | None:
        try:
            safe = security.resolve_safe_path(root_path, rel)
        except (security.SecurityError, OSError, ValueError):
            return None
        try:
            if not safe.is_relative_to(ped_dir):
                return None
            if security.is_sensitive_path(safe):
                return None
        except Exception:
            return None
        return safe

    target = _safe_rel(".pedacito/config.toml")
    if target is None:
        return pairs
    candidate_names: set[str] = {"config.toml.bak"}
    try:
        for entry in ped_dir.iterdir():
            name = entry.name
            if name.startswith("config.toml.reset.") and name.endswith(".bak"):
                candidate_names.add(name)
    except OSError:
        pass
    candidates: list[tuple[float, str, Path]] = []
    for name in sorted(candidate_names):
        rel = f".pedacito/{name}"
        safe = _safe_rel(rel)
        if safe is None or not safe.is_file():
            continue
        try:
            mtime = float(safe.stat().st_mtime)
        except OSError:
            mtime = 0.0
        candidates.append((mtime, name, safe))
    candidates.sort(key=lambda row: (row[0], row[1]), reverse=True)
    for _mtime, name, safe in candidates:
        pairs.append({
            "target": target,
            "backup": safe,
            "target_rel": ".pedacito/config.toml",
            "backup_rel": f".pedacito/{name}",
            "label": name,
            "scope": "project",
        })
        break
    return pairs


def _config_delta(root: Path | None, cfg=None) -> dict[str, Any]:
    pairs = _config_backup_pairs(root)
    if not pairs:
        return {"available": False, "reason": "no config backup found",
                "changes": []}
    pair = pairs[0]
    target = Path(pair["target"])
    backup = Path(pair["backup"])
    current = _load_toml_keys(target) if target.is_file() else {}
    previous = _load_toml_keys(backup)
    changes: list[dict[str, Any]] = []
    keys = sorted(set(current) | set(previous))
    for key in keys[:40]:
        if current.get(key) == previous.get(key):
            continue
        changes.append({
            "key": key[:160],
            "current": _clean_scalar(current.get(key)),
            "last_known_good": _clean_scalar(previous.get(key)),
        })
    return {
        "available": True,
        "kind": "config_backup",
        "source_label": str(pair.get("label") or "")[:160],
        "scope": str(pair.get("scope") or ""),
        "changes": changes,
        "difference_count": len(changes),
    }


def _last_known_good_run(root: Path | None, run_key: str) -> dict[str, Any]:
    if root is None:
        return {"available": False, "reason": "no active project"}
    try:
        d = security.resolve_safe_path(
            Path(root), f".pedacito/{events_mod.EVENT_DIR}")
    except (security.SecurityError, OSError, ValueError):
        return {"available": False, "reason": "no event log directory"}
    if not d.is_dir():
        return {"available": False, "reason": "no event log directory"}
    try:
        files = sorted(d.glob("*.jsonl"), key=lambda p: p.name, reverse=True)
    except OSError:
        return {"available": False, "reason": "cannot list event logs"}
    for path in files[:_MAX_FILES]:
        try:
            safe = security.resolve_safe_path(
                Path(root), f".pedacito/{events_mod.EVENT_DIR}/{path.name}")
            evs = _read_file(safe)
        except (security.SecurityError, OSError, ValueError):
            continue
        if not evs:
            continue
        groups: dict[str, list[dict]] = {}
        for ev in evs:
            key = str(ev.get("session_id") or path.stem)
            groups.setdefault(key, []).append(ev)
        for key in reversed(list(groups)):
            if key == run_key:
                continue
            group = groups[key]
            if _has_seq_gap(group):
                continue
            if not _event_clean_terminal(group):
                continue
            if any(_event_failure_classes(ev) for ev in group):
                continue
            sig = {}
            for ev in group:
                for field in ("model", "provider", "router_route",
                              "router_model", "route"):
                    if ev.get(field) not in (None, "") and field not in sig:
                        sig[field] = _clean_scalar(ev.get(field))
            return {
                "available": True,
                "kind": "run",
                "run": safety.redact(key)[:160],
                "source_label": path.name,
                "event_count": len(group),
                "signature": sig,
            }
    return {"available": False, "reason": "no previous clean run found"}


def last_known_good_delta(
        root: Path | None, cfg=None, *, run_key: str = "",
        events: list[dict] | None = None) -> dict[str, Any]:
    """Compare current config/run against last-known-good local backups."""
    config_delta = _config_delta(root, cfg)
    run_delta = _last_known_good_run(root, str(run_key or ""))
    differences: list[dict[str, Any]] = list(config_delta.get("changes") or [])
    if run_delta.get("available"):
        current_sig: dict[str, Any] = {}
        for ev in events or []:
            if not isinstance(ev, dict):
                continue
            for field in ("model", "provider", "router_route",
                          "router_model", "route"):
                if ev.get(field) not in (None, "") \
                        and field not in current_sig:
                    current_sig[field] = _clean_scalar(ev.get(field))
        old_sig = run_delta.get("signature") or {}
        for field in sorted(set(current_sig) | set(old_sig)):
            if current_sig.get(field) != old_sig.get(field):
                differences.append({
                    "key": f"run.{field}",
                    "current": current_sig.get(field),
                    "last_known_good": old_sig.get(field),
                })
    available = bool(config_delta.get("available")
                     or run_delta.get("available"))
    return {
        "available": available,
        "config": config_delta,
        "run": run_delta,
        "differences": differences[:40],
        "difference_count": len(differences),
        "read_only": True,
    }


def rollback_preview(
        root: Path | None, cfg=None, *,
        last_known_good: dict[str, Any] | None = None) -> dict[str, Any]:
    """Deterministic read-only preview of a settings rollback.

    No setting is changed until `apply_rollback(..., approved=True,
    preview_id=...)` is called with the exact preview id.
    """
    delta = last_known_good if isinstance(last_known_good, dict) \
        else last_known_good_delta(root, cfg)
    config_delta = delta.get("config") or {}
    if not config_delta.get("available"):
        return {
            "available": False,
            "requires_approval": True,
            "approved": False,
            "applied": False,
            "mutates_settings": False,
            "kind": "config",
            "changes": [],
            "preview_id": "",
            "reason": config_delta.get("reason")
            or "no last-known-good config backup found",
        }
    changes = list(config_delta.get("changes") or [])
    digest = hashlib.sha256(json.dumps({
        "source": config_delta.get("source_label", ""),
        "changes": changes,
    }, sort_keys=True, default=str).encode("utf-8")).hexdigest()[:24]
    return {
        "available": True,
        "requires_approval": True,
        "approved": False,
        "applied": False,
        "mutates_settings": True,
        "kind": "config",
        "source_label": config_delta.get("source_label", ""),
        "scope": config_delta.get("scope", ""),
        "changes": changes,
        "difference_count": len(changes),
        "preview_id": digest,
        "warnings": [
            "Applying this rollback changes local settings only after "
            "explicit approval; use the exact preview_id.",
        ],
    }


def apply_rollback(root: Path | None = None, cfg=None, *,
                   approved: bool = False,
                   preview_id: str | None = None) -> dict[str, Any]:
    """Apply the previewed config rollback only with explicit approval."""
    preview = rollback_preview(root, cfg)
    if not preview.get("available"):
        return {"ok": False, "applied": False, "refused": True,
                "requires_approval": True, "preview": preview,
                "reason": preview.get("reason") or "no rollback available"}
    if approved is not True:
        return {"ok": False, "applied": False, "refused": True,
                "requires_approval": True, "preview": preview,
                "reason": "explicit approval is required before mutating "
                          "settings"}
    if not preview_id or str(preview_id) != preview.get("preview_id"):
        return {"ok": False, "applied": False, "refused": True,
                "requires_approval": True, "preview": preview,
                "reason": "preview_id does not match the current rollback "
                          "preview"}
    pairs = _config_backup_pairs(root)
    if not pairs:
        return {"ok": False, "applied": False, "refused": True,
                "requires_approval": True, "preview": preview,
                "reason": "config backup disappeared"}
    pair = pairs[0]
    if root is None:
        return {"ok": False, "applied": False, "refused": True,
                "requires_approval": True, "preview": preview,
                "reason": "project root is required for settings rollback"}
    root_path = Path(root).expanduser()
    try:
        ped_dir = security.resolve_safe_path(root_path, ".pedacito")
        target = security.resolve_safe_path(
            root_path, str(pair.get("target_rel") or ".pedacito/config.toml"))
        backup = security.resolve_safe_path(
            root_path, str(pair.get("backup_rel") or ""))
        if not target.is_relative_to(ped_dir) \
                or not backup.is_relative_to(ped_dir):
            raise security.SecurityError(
                "config rollback target escapes the project .pedacito dir")
        if security.is_sensitive_path(target) \
                or security.is_sensitive_path(backup):
            raise security.SecurityError(
                "config rollback refuses a sensitive path")
        pre_backup = target.with_name(target.name + ".pre-rollback.bak")
        if not pre_backup.is_relative_to(ped_dir):
            raise security.SecurityError(
                "rollback backup escapes the project .pedacito dir")
    except (security.SecurityError, OSError, ValueError) as exc:
        return {"ok": False, "applied": False, "refused": True,
                "requires_approval": True, "preview": preview,
                "reason": f"rollback refused: {exc}"}
    try:
        backup_text, backup_style = fileio.read(backup)
        if target.exists():
            current_text, current_style = fileio.read(target)
            fileio.write(pre_backup, current_text, current_style)
        fileio.write(target, backup_text, backup_style)
    except Exception as exc:
        return {"ok": False, "applied": False, "refused": True,
                "preview": preview,
                "reason": f"rollback failed: {type(exc).__name__}"}
    return {
        "ok": True,
        "applied": True,
        "refused": False,
        "requires_approval": True,
        "preview_id": preview.get("preview_id"),
        "source_label": preview.get("source_label"),
        "changes": preview.get("changes") or [],
        "rollback_backup": target.name + ".pre-rollback.bak",
    }


# ----------------------------------------------------- post-edit redaction

def _redact_json_structure(value: Any, *, root: Path | None,
                           stats: dict[str, int]) -> tuple[Any, bool]:
    """Recursively redact JSON string values/keys via `redact_debug_text`."""
    if isinstance(value, str):
        clean = redact_debug_text(value, root=root, stats=stats)
        return clean, clean != value
    if isinstance(value, list):
        changed = False
        out_list = []
        for item in value:
            clean, item_changed = _redact_json_structure(
                item, root=root, stats=stats)
            out_list.append(clean)
            changed = changed or item_changed
        return out_list, changed
    if isinstance(value, dict):
        changed = False
        out_dict: dict[str, Any] = {}
        for key, item in value.items():
            clean_key = str(key)
            clean_key_redacted = redact_debug_text(
                clean_key, root=root, stats=stats)
            if clean_key_redacted != clean_key:
                changed = True
            clean_item, item_changed = _redact_json_structure(
                item, root=root, stats=stats)
            out_dict[clean_key_redacted] = clean_item
            changed = changed or item_changed
        return out_dict, changed
    return value, False


def recheck_redaction(edited_text: str, *, root: Path | None = None
                      ) -> dict[str, Any]:
    """Gate re-run after a user edits a shareable report.

    Scrubs newly introduced secrets (e.g. `sk-test-canary-12345`) and private
    paths (e.g. `/mnt/hdd/projects/pedacito`) before copy/save/export. When the
    input is valid JSON, redaction walks the JSON structure and reserializes
    valid JSON instead of applying line-based header scrubbing to serialized
    JSON text. Returns `ok` = the original text was already clean;
    `text`/`clean_text` is the safe text to export.
    """
    original = str(edited_text or "")
    stats: dict[str, int] = {}
    residual: list[dict[str, Any]] = []
    is_json = True
    try:
        parsed = json.loads(original)
    except (TypeError, ValueError):
        is_json = False
        parsed = None
    if is_json:
        cleaned_obj, changed = _redact_json_structure(
            parsed, root=root, stats=stats)
        if changed:
            # A second structural pass catches anything newly exposed by key
            # redaction without ever regex-scrubbing serialized JSON text.
            cleaned_obj, changed_again = _redact_json_structure(
                cleaned_obj, root=root, stats=stats)
            changed = changed or changed_again
            cleaned = json.dumps(cleaned_obj, ensure_ascii=False, indent=2,
                                 default=str)
            if original.endswith("\r\n"):
                cleaned += "\r\n"
            elif original.endswith("\n"):
                cleaned += "\n"
        else:
            cleaned = original
    else:
        cleaned = redact_debug_text(original, root=root, stats=stats)
        try:
            from . import security as security_mod
            if security_mod.scan_text_for_secrets(cleaned):
                cleaned = security_mod.redact_secrets_in_text(cleaned)
                residual.append({"kind": "secret_residual", "count": 1})
            if safety.has_secret(cleaned):
                cleaned = safety.redact(cleaned)
                residual.append({"kind": "secret_residual", "count": 1})
            path_cleaned, path_count = safety.redact_private_paths_counted(
                cleaned, "<PATH>")
            if path_count:
                cleaned = path_cleaned
                residual.append({"kind": "private_path_residual",
                                 "count": path_count})
        except Exception:
            cleaned = safety.redact(safety.redact_private_paths(cleaned))
    findings: list[dict[str, Any]] = []
    for key in ("headers", "redacted", "masked", "project_paths",
                "home_paths", "private_paths", "usernames"):
        count = int(stats.get(key, 0) or 0)
        if count > 0:
            findings.append({"kind": key, "count": count})
    for item in residual:
        key = item["kind"]
        existing = next((f for f in findings if f["kind"] == key), None)
        if existing:
            existing["count"] += item["count"]
        else:
            findings.append(item)
    changed = cleaned != original
    clean = not changed and not findings
    return {
        "ok": bool(clean),
        "clean": bool(clean),
        "safe": True,
        "changed": bool(changed),
        "blocked": False,
        "action": "scrubbed" if changed else "none",
        "text": cleaned,
        "clean_text": cleaned,
        "scrubbed_text": cleaned,
        "redacted_text": cleaned,
        "findings": findings,
        "violations": findings,
        "count": sum(int(f.get("count", 0)) for f in findings),
        "stats": stats,
    }


def recheck_redaction_text(edited_text: str, *,
                           root: Path | None = None) -> str:
    """Convenience wrapper returning only the scrubbed shareable text."""
    return str(recheck_redaction(edited_text, root=root).get("text") or "")


# -------------------------------------------- optional hosted assistance

_HOSTED_LOCK = threading.Lock()
_HOSTED_PREVIEWS: dict[str, dict[str, Any]] = {}
_HOSTED_PROCESS_KEY = secrets.token_bytes(32)
_HOSTED_CONSENTS_TTL = 900.0
_HOSTED_STATE_DIR_NAME = "diagnostic-state"
_HOSTED_CONSENTS_NAME = "hosted_consents.json"
_HOSTED_KEY_NAME = "hosted_consents.key"


def _coerce_max_cost(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        cap = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(cap) or cap <= 0:
        return None
    return round(cap, 6)


def _normalize_record_for_hosted(source: Any) -> dict[str, Any]:
    if isinstance(source, DebugReport):
        rec = source.packet.diagnostic_record or {}
        return dict(rec) if isinstance(rec, dict) else {}
    if isinstance(source, dict):
        inner = source.get("diagnostic_record")
        if isinstance(inner, dict):
            return dict(inner)
        if "failure_class" in source or "observed_facts" in source:
            return dict(source)
        inner = source.get("record") or source.get("diagnostic")
        if isinstance(inner, dict):
            return dict(inner)
    attr = getattr(source, "diagnostic_record", None)
    if isinstance(attr, dict):
        return dict(attr)
    return {}


def hosted_assist_payload(source: Any, *, root: Path | None = None
                          ) -> dict[str, Any]:
    """Build the exact, strictly redacted outbound payload preview."""
    record = _normalize_record_for_hosted(source)
    stats: dict[str, int] = {}
    safe_record = _redact_structure(record, root, stats)
    payload: dict[str, Any] = {
        "schema": "pedacito.hosted-diagnostic-payload/1",
        "diagnostic_schema": str(safe_record.get("schema")
                                 or DIAGNOSTIC_SCHEMA),
        "failure_class": str(safe_record.get("failure_class") or "unknown"),
        "healthy": bool(safe_record.get("healthy")),
        "summary": str(safe_record.get("summary") or "")[:240],
        "observed_facts": list(safe_record.get("observed_facts") or [])[:20],
        "evidence_ids": list(safe_record.get("evidence_ids") or [])[:20],
        "hypotheses": list(safe_record.get("hypotheses") or [])[:10],
        "missing_info": list(safe_record.get("missing_info") or [])[:10],
        "next_read_only_check": str(
            safe_record.get("next_read_only_check") or "")[:240],
        "next_read_only_checks": (
            list(safe_record.get("next_read_only_checks") or [])[:5]),
        "checks": list(safe_record.get("checks") or [])[:10],
        "timeline": list(safe_record.get("timeline") or [])[:25],
        "links": dict(safe_record.get("links") or {}),
        "redaction_stats": {
            str(k): int(v) for k, v in stats.items() if int(v or 0) > 0
        },
    }
    payload = _redact_structure(payload, root, stats)
    payload["redaction_stats"] = {
        str(k): int(v) for k, v in stats.items() if int(v or 0) > 0
    }
    text = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), default=str)
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return {
        "payload": payload,
        "payload_text": text,
        "payload_json": text,
        "payload_preview": payload,
        "payload_sha256": digest,
    }


def _hosted_messages(payload_text: str) -> tuple[list[dict[str, str]], int]:
    messages = [
        {"role": "system", "content": (
            "You are a careful bug-triage assistant for Pedacito. Read the "
            "redacted structured diagnostic payload and reply with ONE strict "
            "JSON object matching the schema. Use only evidence present in "
            "the payload; when insufficient set suspected_cause_bucket to "
            "\"Unverified\". Never invent logs, secrets, commands, or prose "
            "outside the JSON.")},
        {"role": "user", "content": (
            "SCHEMA:\n"
            + json.dumps(DEBUG_DIAGNOSIS_SCHEMA, ensure_ascii=False,
                         sort_keys=True)
            + "\n\nPAYLOAD:\n" + payload_text)},
    ]
    return messages, 900


def _hosted_state_paths(create: bool = False
                        ) -> tuple[Path, Path] | None:
    """User-local consent ledger paths; never inside the project workspace."""
    try:
        from . import config as config_mod
        user_cfg = Path(getattr(config_mod, "USER_CONFIG")).expanduser()
    except Exception:
        return None
    try:
        state_dir = user_cfg.parent / _HOSTED_STATE_DIR_NAME
        if create:
            state_dir.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(state_dir, 0o700)
            except OSError:
                pass
        if not state_dir.is_dir():
            return None
    except Exception:
        return None
    return (state_dir / _HOSTED_CONSENTS_NAME,
            state_dir / _HOSTED_KEY_NAME)


def _consents_path(root: Path | None = None) -> Path | None:
    """Compatibility helper: path to the user-local consent ledger only."""
    paths = _hosted_state_paths(create=False)
    return paths[0] if paths is not None else None


def _read_key_file(key_path: Path) -> bytes | None:
    try:
        if not key_path.is_file():
            return None
        raw = key_path.read_bytes()
    except OSError:
        return None
    return raw if len(raw) >= 16 else None


def _read_or_create_key(key_path: Path) -> bytes | None:
    raw = _read_key_file(key_path)
    if raw is not None:
        return raw
    try:
        raw = secrets.token_bytes(32)
        fileio.write_bytes(key_path, raw, mode=0o600)
        try:
            os.chmod(key_path, 0o600)
        except OSError:
            pass
        return raw
    except Exception:
        return None


def _consent_canonical(token: str, entry: dict[str, Any]) -> bytes:
    try:
        cap = _coerce_max_cost(entry.get("max_cost_usd"))
    except Exception:
        cap = None
    try:
        issued = float(entry.get("issued_at") or 0.0)
    except (TypeError, ValueError):
        issued = 0.0
    data = {
        "token": str(token),
        "payload_sha256": str(entry.get("payload_sha256") or ""),
        "max_cost_usd": cap,
        "issued_at": issued,
        "used": bool(entry.get("used")),
    }
    return json.dumps(data, ensure_ascii=True, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


def _sign_consent(key: bytes, token: str,
                  entry: dict[str, Any]) -> str:
    return hmac.new(key, _consent_canonical(token, entry),
                    hashlib.sha256).hexdigest()


def _verify_consent(key: bytes, token: str, entry: Any) -> bool:
    if not isinstance(entry, dict):
        return False
    sig = str(entry.get("signature") or "")
    if not sig:
        return False
    expected = _sign_consent(key, token, entry)
    return hmac.compare_digest(sig, expected)


def _consent_entry_expired(entry: dict[str, Any],
                           now: float | None = None) -> bool:
    try:
        issued = float(entry.get("issued_at") or 0.0)
    except (TypeError, ValueError):
        return True
    if issued <= 0:
        return True
    now = time.time() if now is None else float(now)
    if issued - now > 60.0:
        return True
    return (now - issued) > _HOSTED_CONSENTS_TTL


def _read_consent_store(path: Path | None) -> dict[str, Any]:
    if path is None or not path.is_file():
        return {}
    try:
        data = json.loads(fileio.read_text(path))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _write_consent_store(path: Path | None,
                         data: dict[str, Any]) -> bool:
    if path is None:
        return False
    try:
        text = json.dumps(data, ensure_ascii=True, sort_keys=True,
                          separators=(",", ":")) + "\n"
        fileio.write_bytes(path, text.encode("utf-8"), mode=0o600)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        return True
    except Exception:
        return False


def _issue_hosted_consent(
        token: str, payload_hash: str, cap: float | None,
        root: Path | None = None) -> bool:
    cap = _coerce_max_cost(cap)
    if cap is None or not token:
        return False
    now = time.time()
    base_entry = {
        "payload_sha256": str(payload_hash),
        "max_cost_usd": cap,
        "issued_at": now,
        "used": False,
    }
    memory_entry = dict(base_entry)
    memory_entry["signature"] = _sign_consent(
        _HOSTED_PROCESS_KEY, token, memory_entry)
    memory_entry["_persisted"] = False
    persisted = False
    try:
        paths = _hosted_state_paths(create=True)
        if paths is not None:
            ledger_path, key_path = paths
            key = _read_or_create_key(key_path)
            if key is not None:
                stored_entry = dict(base_entry)
                stored_entry["signature"] = _sign_consent(
                    key, token, stored_entry)
                store = _read_consent_store(ledger_path)
                now_check = time.time()
                store = {
                    k: v for k, v in store.items()
                    if isinstance(v, dict)
                    and not _consent_entry_expired(v, now_check)
                }
                store[token] = stored_entry
                if len(store) > 32:
                    for old in sorted(
                            store, key=lambda k: float(
                                (store[k] or {}).get("issued_at") or 0.0)
                    )[:-32]:
                        store.pop(old, None)
                if _write_consent_store(ledger_path, store):
                    persisted = True
                    memory_entry["_persisted"] = True
                    memory_entry["signature"] = stored_entry["signature"]
    except Exception:
        persisted = False
    if not persisted:
        memory_entry["signature"] = _sign_consent(
            _HOSTED_PROCESS_KEY, token, memory_entry)
        memory_entry["_persisted"] = False
    with _HOSTED_LOCK:
        _HOSTED_PREVIEWS[token] = memory_entry
    return True


def _lookup_consent_entry(token: str):
    """Validated `(entry, source, key, store, ledger_path)` or None."""
    mem = _HOSTED_PREVIEWS.get(token)
    paths = _hosted_state_paths(create=False)
    key = None
    if paths is not None:
        key = _read_key_file(paths[1])
    if isinstance(mem, dict) and mem.get("_persisted") is True:
        if _consent_entry_expired(mem):
            return None
        if paths is None or key is None:
            return None
        store = _read_consent_store(paths[0])
        entry = store.get(token)
        if not isinstance(entry, dict):
            return None
        if not _verify_consent(key, token, entry):
            return None
        return entry, "store", key, store, paths[0]
    if paths is not None and key is not None:
        store = _read_consent_store(paths[0])
        if token in store:
            entry = store[token]
            if not isinstance(entry, dict):
                return None
            if not _verify_consent(key, token, entry):
                return None
            return entry, "store", key, store, paths[0]
    if isinstance(mem, dict):
        check_entry = {
            k: v for k, v in mem.items()
            if k not in ("_persisted",)
        }
        if not _verify_consent(_HOSTED_PROCESS_KEY, token, check_entry):
            return None
        return mem, "memory", _HOSTED_PROCESS_KEY, None, None
    return None


def _consume_hosted_consent(
        token: str, payload_hash: str, cap: float | None,
        root: Path | None = None) -> bool:
    if not token:
        return False
    cap = _coerce_max_cost(cap)
    if cap is None:
        return False
    token = str(token)
    with _HOSTED_LOCK:
        found = _lookup_consent_entry(token)
        if found is None:
            return False
        entry, source, key, store, ledger_path = found
        if entry.get("used") is True:
            return False
        if _consent_entry_expired(entry):
            return False
        if str(entry.get("payload_sha256") or "") != str(payload_hash):
            return False
        stored_cap = _coerce_max_cost(entry.get("max_cost_usd"))
        if stored_cap is None or cap is None:
            return False
        if abs(float(stored_cap) - float(cap)) > 1e-9:
            return False
        now = time.time()
        if source == "store":
            updated = dict(entry)
            updated["used"] = True
            updated["used_at"] = now
            updated["signature"] = _sign_consent(key, token, updated)
            store[token] = updated
            if not _write_consent_store(ledger_path, store):
                return False
            mem = dict(updated)
            mem["_persisted"] = True
            mem["signature"] = _sign_consent(
                _HOSTED_PROCESS_KEY, token, updated)
            _HOSTED_PREVIEWS[token] = mem
        else:
            updated = dict(entry)
            updated["used"] = True
            updated["used_at"] = now
            updated.pop("_persisted", None)
            updated["signature"] = _sign_consent(
                _HOSTED_PROCESS_KEY, token, updated)
            updated["_persisted"] = False
            _HOSTED_PREVIEWS[token] = updated
        return True


def preview_hosted_assist(
        source: Any, *, root: Path | None = None, max_cost: Any = None,
        run_id: str = "last", cfg=None, now: float | None = None
        ) -> dict[str, Any]:
    """Deterministic local preview for optional hosted diagnostics.

    Zero model calls and zero network calls. The preview shows the exact
    redacted payload and issues a one-use consent token bound to that payload
    and the finite max-cost cap.
    """
    if isinstance(source, (str, Path)):
        root = Path(source)
        source = build_diagnostic_record(
            root, run_id, cfg, now=now, include_doctor=cfg is not None)
    payload_info = hosted_assist_payload(source, root=root)
    cap = _coerce_max_cost(max_cost)
    token = ""
    if cap is not None:
        candidate = secrets.token_urlsafe(24)
        if _issue_hosted_consent(
                candidate, payload_info["payload_sha256"], cap, root):
            token = candidate
    messages, max_tokens = _hosted_messages(payload_info["payload_text"])
    preview = {
        "schema": HOSTED_ASSIST_SCHEMA,
        "ready": bool(cap is not None and token),
        "consent_required": True,
        "requires_explicit_consent": True,
        "one_use": True,
        "hosted": True,
        "consent_token": token,
        "consent_id": token,
        "payload": payload_info["payload"],
        "payload_preview": payload_info["payload"],
        "payload_text": payload_info["payload_text"],
        "payload_json": payload_info["payload_json"],
        "payload_sha256": payload_info["payload_sha256"],
        "max_cost_usd": cap,
        "max_cost_required": True,
        "max_cost_valid": cap is not None,
        "outbound": {
            "messages": messages,
            "max_tokens": max_tokens,
            "json_schema": DEBUG_DIAGNOSIS_SCHEMA,
            "stream": False,
        },
        "model_calls": 0,
        "network_calls": 0,
        "local_only_until_consent": True,
    }
    if cap is None:
        preview["max_cost_error"] = "max_cost must be a finite number > 0"
    return preview


hosted_preview = preview_hosted_assist


def _stored_consent_cap(token: str, root: Path | None = None) -> float | None:
    if not token:
        return None
    with _HOSTED_LOCK:
        found = _lookup_consent_entry(str(token))
        if found is None:
            return None
        entry = found[0]
        if entry.get("used") is True or _consent_entry_expired(entry):
            return None
        return _coerce_max_cost(entry.get("max_cost_usd"))


def run_hosted_assist(
        source: Any, *, consent: bool = False,
        preview_token: str | None = None, max_cost: Any = None,
        root: Path | None = None, cfg=None, client=None,
        now: float | None = None) -> dict[str, Any]:
    """Run one optional hosted diagnostic call after explicit one-use consent.

    Refuses with 0 model/network calls unless `consent is True`, a valid
    unconsumed preview token matches the exact payload and a finite
    positive max-cost cap is present.
    """
    base_refusal = {
        "ok": False,
        "refused": True,
        "consent_required": True,
        "one_use": True,
        "model_calls": 0,
        "network_calls": 0,
        "live_calls": 0,
    }
    if consent is not True:
        return {**base_refusal,
                "reason": "explicit one-use consent is required before any "
                          "hosted model call"}
    if not preview_token:
        return {**base_refusal,
                "reason": "a preview consent token from the exact payload "
                          "preview is required"}
    if isinstance(source, (str, Path)):
        root = Path(source)
        source = build_diagnostic_record(
            root, "last", cfg, now=now, include_doctor=cfg is not None)
    payload_info = hosted_assist_payload(source, root=root)
    requested_cap = _coerce_max_cost(max_cost) if max_cost is not None \
        else None
    if max_cost is not None and requested_cap is None:
        return {**base_refusal,
                "reason": "max_cost must be a finite number > 0"}
    effective_cap = requested_cap if requested_cap is not None \
        else _stored_consent_cap(preview_token, root)
    if effective_cap is None:
        return {**base_refusal,
                "reason": "a finite max_cost cap > 0 is required before any "
                          "hosted model call"}
    if client is None and cfg is None:
        return {**base_refusal,
                "reason": "no model client or config is available"}
    if not _consume_hosted_consent(
            str(preview_token), payload_info["payload_sha256"],
            effective_cap, root):
        return {**base_refusal,
                "reason": "consent token is invalid, does not match the "
                          "current payload/cap, or was already used"}
    messages, budget = _hosted_messages(payload_info["payload_text"])
    model_status = "ok"
    fallback_reason = ""
    reply = None
    try:
        active = client
        run_cfg = cfg
        if active is None:
            import copy
            from .llm import LLMClient
            if run_cfg is not None:
                try:
                    run_cfg = copy.copy(run_cfg)
                    run_cfg.max_cost = effective_cap
                except Exception:
                    run_cfg = cfg
            active = LLMClient(run_cfg)
        try:
            reply = active.chat(
                messages, max_tokens=budget,
                json_schema=DEBUG_DIAGNOSIS_SCHEMA, stream=False)
        except TypeError:
            reply = active.chat(messages, max_tokens=budget)
    except Exception as exc:
        model_status = "fallback"
        fallback_reason = f"{type(exc).__name__}: {exc}"[:160]
    parsed = _validate_diagnosis(
        _extract_json_reply(reply), root=None, stats={}) if reply is not None \
        else None
    findings: list[dict[str, Any]] = []
    bucket = "Unverified"
    actions: list[str] = []
    if parsed is not None:
        raw_findings, bucket, raw_actions = parsed
        findings = [{
            "category": f.category, "summary": f.summary,
            "citation": f.citation, "evidence": f.evidence,
        } for f in raw_findings]
        actions = list(raw_actions)
    else:
        if reply is not None and not fallback_reason:
            model_status = "fallback"
            fallback_reason = "model reply did not match diagnosis schema"
        elif not fallback_reason:
            model_status = "fallback"
            fallback_reason = "model returned no reply"
    model_used = ""
    if cfg is not None:
        model_used = redact_debug_text(
            str(getattr(cfg, "model", "") or ""), root=root)[:160]
    fallback_reason = redact_debug_text(
        fallback_reason, root=root)[:160] if fallback_reason else ""
    return {
        "ok": True,
        "refused": False,
        "consent_required": True,
        "one_use": True,
        "consent_consumed": True,
        "model_status": model_status,
        "model_calls": 1,
        "network_calls": 1,
        "live_calls": 1,
        "max_cost_usd": effective_cap,
        "payload_sha256": payload_info["payload_sha256"],
        "model_used": model_used,
        "findings": findings,
        "suspected_cause_bucket": bucket,
        "next_actions": actions,
        "model_fallback_reason": fallback_reason,
        "redacted": True,
    }


hosted_assist = run_hosted_assist
hosted_assist_preview = preview_hosted_assist
request_hosted_assist = run_hosted_assist
redaction_recheck = recheck_redaction


def diagnostic_payload(record: Any) -> dict[str, Any]:
    """JSON-ready copy of a DiagnosticRecord or arbitrary diagnostic dict."""
    if isinstance(record, dict):
        return json.loads(json.dumps(record, ensure_ascii=False,
                                     default=str))
    if hasattr(record, "to_dict"):
        return json.loads(json.dumps(record.to_dict(), ensure_ascii=False,
                                     default=str))
    return {}


def recovery_plan(root: Path | None = None, cfg=None, *,
                  record: dict[str, Any] | None = None,
                  run_id: str = "last") -> dict[str, Any]:
    """Return the deterministic read-only-first recovery plan for a record."""
    if not isinstance(record, dict):
        record = build_diagnostic_record(
            root, run_id, cfg, include_doctor=cfg is not None)
    raw_plan = record.get("recovery_plan")
    plan = dict(raw_plan) if isinstance(raw_plan, dict) else {}
    plan.setdefault("read_only_checks", _readonly_checks_for(
        str(record.get("failure_class") or "unknown")))
    plan.setdefault("last_known_good", record.get("last_known_good_delta")
                    or record.get("last_known_good") or {})
    if not isinstance(plan.get("rollback_preview"), dict):
        plan.setdefault("rollback_preview", rollback_preview(root, cfg))
    plan.setdefault("requires_approval_for_mutation", True)
    plan.setdefault("mutations_executed", False)
    plan.setdefault("never_execute_commands_from_logs", True)
    return plan


build_recovery_plan = recovery_plan
