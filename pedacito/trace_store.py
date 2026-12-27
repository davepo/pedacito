"""Unified, read-only Execution Trace Inspector backend (WP-8001).

`build_execution_trace` assembles a live, searchable, hierarchical span tree
from the typed event logs (`.pedacito/events/*.jsonl`), the prompt provenance
reports (`.pedacito/prompt_reports/*.json`) and the deterministic autopsy, so
the GUI can render a single failure/provenance timeline without any model call
or network access.

Everything here is strictly read-only: every path is resolved through
`security.resolve_safe_path` (an escaping symlink/junction is refused), every
string field is redacted through `safety.redact` plus
`security.redact_secrets_in_text`, spans are capped, and no secret ever leaves
the local project. Missing or empty logs degrade to an empty trace with
`autopsy_category == "unknown"`, never to a diagnosis.

The span tree is `turn -> {prompt, llm_call, tool, gate, compaction, autopsy}`:
the root `turn` span carries the whole run, each typed event becomes one child
span, and a final `autopsy` span summarizes the run's classified outcome.
Durations come from consecutive monotonic/relative event clocks `t` (or an
explicit `elapsed_ms`/`duration_ms`/`seconds`), and the KV-cache prefix
invariant (`messages[0:2]`) is surfaced as `prefix_hash` + `prefix_boundary_idx`.
"""

from __future__ import annotations

import ast
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import events as events_mod
from . import prompt_inspect
from . import safety, security
from . import autopsy as autopsy_mod
from . import context_manager as context_manager_mod
from . import hybrid_routing

TRACE_SCHEMA_VERSION = 1

# Bounds. A runaway event log is capped rather than allowed to grow a payload
# without bound; the trace is an inspector, not a replay of the whole run.
MAX_SPANS = 2000
MAX_SUMMARY = 400
MAX_PAYLOAD_STR = 200
MAX_PAYLOAD_ITEMS = 20
_MAX_EVENT_FILES = 8
_MAX_EVENTS_PER_FILE = 20000

# The messages[0:2] KV-cache prefix boundary (the small-model moat invariant).
_PREFIX_BOUNDARY_IDX = 2


@dataclass(frozen=True)
class TraceSpan:
    span_id: str
    parent_id: str                 # "" for root turn span
    turn_index: int
    kind: str                      # "turn" | "prompt" | "llm_call" | "tool" | "gate" | "compaction" | "autopsy"
    name: str                      # e.g. "gather:step:3", "tool:read", "verify:syntax"
    start_ms: float
    duration_ms: float
    tokens_in: int = 0
    tokens_out: int = 0
    cache_read_tokens: int = 0
    prefix_hash: str = ""
    prefix_boundary_idx: int = 2   # messages[0:2] KV-cache boundary
    status: str = "ok"             # "ok" | "warn" | "error" | "paused"
    summary: str = ""              # redacted, bounded <= 400 chars
    payload: dict[str, Any] = field(default_factory=dict)  # redacted structured metadata


@dataclass(frozen=True)
class ExecutionTrace:
    version: int
    session_id: str
    run_id: str
    model: str
    provider: str
    started_at: float
    total_duration_ms: float
    kv_cache_hit_pct: float
    prefix_hash: str
    autopsy_category: str
    autopsy_next_steps: tuple[str, ...]
    prompt_sections: tuple[dict[str, Any], ...]
    schema_actions: tuple[str, ...]
    spans: tuple[TraceSpan, ...]
    # Semantic-routing telemetry of the run ({} when no router ran).
    routing: dict[str, Any] = field(default_factory=dict)
    # WP-9801: the run's execution-loop decision from the canonical
    # `loop_selected` event ({} when the run recorded none).
    loop: dict[str, Any] = field(default_factory=dict)
    # W088: JSONL completeness diagnostics for the selected run log. Malformed
    # or mid-write-truncated records are never silently dropped from view.
    malformed_records: int = 0
    truncated_records: int = 0
    total_lines: int = 0
    incomplete: bool = False
    root_task_id: str = ""
    attempt_id: int = 1
    workspace_revision: dict[str, Any] | str | None = None
    strategy_reason: str = ""
    phase_timings: dict[str, float] = field(default_factory=dict)
    first_useful_action: dict[str, Any] | None = None
    cache_hit_measured: float | None = None
    cache_hit_source: str = "unknown"
    context_inspector: dict[str, Any] = field(default_factory=dict)
    # WP-9805A: ONE shared structured diagnostic record (local-only, 0 calls).
    diagnostic_record: dict[str, Any] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# redaction / bounds
# ---------------------------------------------------------------------------

def _redact(text: str) -> str:
    """The full local redaction pipeline for one string: mask secret-looking
    values, then scan-and-replace unacknowledged credentials."""
    return security.redact_secrets_in_text(safety.redact(str(text or "")))


def _bounded(text: str, cap: int = MAX_SUMMARY) -> str:
    return _redact(text)[:cap]


def _redact_key(key) -> str:
    """A redacted, bounded dict key: a secret-shaped key can never pass through."""
    return _redact(str(key))[:80]


def _redact_payload(value: Any, depth: int = 0) -> Any:
    """A bounded, fully redacted structured payload (never raw project text)."""
    if depth > 4:
        return None
    if isinstance(value, str):
        return _redact(value)[:MAX_PAYLOAD_STR]
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    if isinstance(value, (list, tuple)):
        return [_redact_payload(v, depth + 1)
                for v in list(value)[:MAX_PAYLOAD_ITEMS]]
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key in list(value)[:MAX_PAYLOAD_ITEMS]:
            out[_redact_key(key)] = _redact_payload(value[key], depth + 1)
        return out
    return _redact(str(value))[:MAX_PAYLOAD_STR]


def _redact_diagnostic_record(value: Any, depth: int = 0) -> Any:
    """Redact/bound the shared diagnostic record without dropping its fields.

    Unlike `_redact_payload` (capped at 20 dict keys for span payloads), the
    diagnostic record keeps all its contract keys (timeline, facts, recovery).
    """
    if depth > 6:
        return None
    if isinstance(value, str):
        return _redact(value)[:MAX_SUMMARY]
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    if isinstance(value, (list, tuple)):
        return [_redact_diagnostic_record(v, depth + 1)
                for v in list(value)[:60]]
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key in list(value)[:160]:
            out[_redact_key(key)] = _redact_diagnostic_record(
                value[key], depth + 1)
        return out
    return _redact(str(value))[:MAX_SUMMARY]


def _as_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _as_float(value: Any) -> float:
    try:
        return float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0


# ---------------------------------------------------------------------------
# event -> span kind mapping
# ---------------------------------------------------------------------------

# Typed event kind -> (span kind, fallback name). Only these events become
# spans; terminal bookkeeping events ("exit", "finish", "session_start", ...)
# are deliberately omitted from the tree (the autopsy span carries the outcome).
_SPAN_KINDS: dict[str, tuple[str, str]] = {
    "call": ("llm_call", "llm:call"),
    "llm_start": ("llm_call", "llm:start"),
    "step": ("tool", "tool:step"),
    "tool_result": ("tool", "tool:result"),
    "task": ("tool", "tool:task"),
    "gate_error": ("gate", "gate:error"),
    "verify": ("gate", "gate:verify"),
    "permission_decision": ("gate", "gate:permission"),
    "permission_request": ("gate", "gate:permission"),
    "llm_error": ("gate", "gate:llm_error"),
    "prompt_report": ("prompt", "prompt:report"),
    "context_inspector": ("prompt", "prompt:context_inspector"),
    "payload_cut": ("compaction", "compaction:payload_cut"),
    "incremental_partial": ("compaction", "compaction:partial"),
    "budget_stop": ("gate", "gate:budget"),
    "timeout": ("gate", "gate:timeout"),
    "task_budget": ("gate", "gate:budget"),
    "thinking_policy": ("gate", "gate:thinking_policy"),
    "campaign_wp_thinking": ("gate", "gate:thinking_policy"),
}

# Fields that never belong in a span payload (they are surfaced elsewhere).
_EXCLUDED_PAYLOAD = {"seq", "t", "kind", "category", "session_id"}


# ---------------------------------------------------------------------------
# readers
# ---------------------------------------------------------------------------

class EventReadResult(list):
    """List of valid event dicts with W088 JSONL completeness metadata.

    Behaves exactly like a list for existing callers, while `malformed_records`
    counts every unparseable/non-object JSONL line and `truncated_records`
    counts the mid-write rotation tail (a bad final non-empty line)."""

    def __init__(self, events=(), *, malformed_records: int = 0,
                 truncated_records: int = 0, total_lines: int = 0) -> None:
        super().__init__(events)
        self.malformed_records = int(malformed_records)
        self.truncated_records = int(truncated_records)
        self.total_lines = int(total_lines)

    @property
    def malformed_count(self) -> int:
        return self.malformed_records

    @property
    def truncated_count(self) -> int:
        return self.truncated_records

    @property
    def incomplete(self) -> bool:
        return bool(self.malformed_records or self.truncated_records)

    def diagnostics(self) -> dict[str, Any]:
        return {
            "malformed_records": self.malformed_records,
            "truncated_records": self.truncated_records,
            "malformed_count": self.malformed_records,
            "truncated_count": self.truncated_records,
            "total_lines": self.total_lines,
            "incomplete": self.incomplete,
        }


def _read_events(path: Path) -> EventReadResult:
    """Read valid JSON-object records from one JSONL event file, keeping the
    malformed/truncated counts instead of silently discarding bad lines.

    A bad final non-empty line is classified as a `truncated_records` tail
    (mid-write rotation) as well as malformed; bad lines followed by more
    content are mid-file corruption (`malformed_records` only)."""
    out = EventReadResult()
    malformed = 0
    truncated = 0
    examined = 0
    pending_bad = False
    pending_truncatable = False
    had_more = False
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if not line.strip():
                    continue
                if examined >= _MAX_EVENTS_PER_FILE:
                    had_more = True
                    break
                examined += 1
                if pending_bad:
                    malformed += 1
                    pending_bad = False
                    pending_truncatable = False
                try:
                    rec = json.loads(line)
                except ValueError:
                    pending_bad = True
                    pending_truncatable = True
                    continue
                if isinstance(rec, dict):
                    out.append(rec)
                else:
                    pending_bad = True
                    pending_truncatable = False
    except OSError:
        pass
    if pending_bad:
        malformed += 1
        if not had_more and pending_truncatable:
            truncated += 1
    result = EventReadResult(
        out, malformed_records=malformed, truncated_records=truncated,
        total_lines=examined)
    return result


def _diagnose_run_file(root: Path, run_key: str,
                       requested_run: str) -> EventReadResult:
    """Find the event file backing a trace run and return its read diagnostics.

    Bounded/read-only and path-contained exactly like `list_trace_runs`. When
    the requested run is `last`/latest and no valid events exist (for example
    the only record is a truncated tail), the newest event file still supplies
    its incomplete-data counts instead of looking clean."""
    empty = EventReadResult()
    try:
        directory = security.resolve_safe_path(
            root, f".pedacito/{events_mod.EVENT_DIR}")
    except (security.SecurityError, OSError, ValueError):
        return empty
    if not directory.is_dir():
        return empty
    try:
        files = sorted(directory.glob("*.jsonl"),
                       key=lambda p: p.name, reverse=True)
    except OSError:
        return empty
    wanted = str(requested_run or "last").strip() or "last"
    latest = wanted.lower() in ("last", "latest", "")
    first_diag: EventReadResult | None = None
    first_valid_diag: EventReadResult | None = None
    for path in files[:_MAX_EVENT_FILES]:
        rel = f".pedacito/{events_mod.EVENT_DIR}/{path.name}"
        try:
            safe = security.resolve_safe_path(root, rel)
        except (security.SecurityError, OSError, ValueError):
            continue
        diag = _read_events(safe)
        if first_diag is None:
            first_diag = diag
        if diag and first_valid_diag is None:
            first_valid_diag = diag
        keys = [str(ev.get("session_id") or safe.stem) for ev in diag]
        if run_key and (run_key in keys or safe.stem == run_key):
            return diag
    if latest:
        return first_valid_diag or first_diag or empty
    return empty


def _file_started_at(path: Path) -> float:
    """Absolute start epoch seconds, parsed from the log-file name stamp
    (`YYYYmmdd-HHMMSS-pid.jsonl`), else the file's mtime, else 0.0."""
    try:
        date_part, time_part = path.stem.split("-")[:2]
        dt = datetime.strptime(f"{date_part}-{time_part}", "%Y%m%d-%H%M%S")
        # WP-9009: the filename stamp is LOCAL wall-clock time. Interpret it as
        # local time and convert to UTC for the epoch -- never label local time
        # as `timezone.utc`, which shifted `started_at` by the host UTC offset.
        return dt.astimezone(timezone.utc).timestamp()
    except (ValueError, IndexError, AttributeError):
        pass
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


# ---------------------------------------------------------------------------
# span construction
# ---------------------------------------------------------------------------

def _span_name(kind: str, ev: dict) -> str:
    if kind == "tool":
        action = str(ev.get("action") or ev.get("tool") or "step")
        return f"tool:{_redact(action)[:40]}"
    if kind == "gate":
        ev_kind = str(ev.get("kind") or "")
        if ev_kind in ("thinking_policy", "campaign_wp_thinking"):
            wp_id = str(ev.get("wp_id") or "")
            return (f"gate:thinking_policy:{_redact(wp_id)[:24]}"
                    if wp_id else "gate:thinking_policy")
        gate = str(ev.get("gate") or "")
        if gate:
            return f"gate:{_redact(gate)[:40]}"
        kinds = ev.get("kinds")
        if kinds:
            joined = ",".join(str(k) for k in kinds)
            return f"verify:{_redact(joined)[:40]}"
        return "gate:permission"
    if kind == "llm_call":
        site = str(ev.get("site") or "")
        return f"llm:{_redact(site)[:40]}" if site else "llm:call"
    if kind == "prompt":
        if str(ev.get("kind") or "") == "context_inspector":
            return "prompt:context_inspector"
        return "prompt:report"
    if kind == "compaction":
        return f"compaction:{_redact(str(ev.get('kind') or 'event'))[:40]}"
    return _redact(str(ev.get("kind") or kind))[:60]


def _span_status(ev: dict) -> str:
    if ev.get("category"):
        return "error"
    if ev.get("ok") is False:
        return "error"
    if ev.get("failed"):
        return "error"
    if str(ev.get("stopped") or "") == "timeout":
        return "error"
    if _as_int(ev.get("errors")) > 0:
        return "warn"
    return "ok"


def _span_summary(ev: dict, kind: str) -> str:
    if kind == "llm_call":
        tin = _as_int(ev.get("tokens_in") or ev.get("prompt_tokens"))
        tout = _as_int(ev.get("tokens_out") or ev.get("completion_tokens"))
        cache = _as_int(ev.get("cache_read_tokens") or ev.get("cached_tokens"))
        bits = f"{tin} in / {tout} out"
        if cache:
            bits += f" ({cache} cached)"
        return _bounded(bits)
    if kind == "tool":
        action = str(ev.get("action") or "")
        target = str(ev.get("file") or "")
        return _bounded(f"{action} {target}".strip() or str(ev.get("kind") or "step"))
    if kind == "gate":
        ev_kind = str(ev.get("kind") or "")
        if ev_kind in ("thinking_policy", "campaign_wp_thinking"):
            wp_id = str(ev.get("wp_id") or "")
            req = str(ev.get("requested_level") or "default")
            eff = str(ev.get("effective_level") or req)
            clamped = " (clamped)" if ev.get("clamped") else ""
            reason = str(ev.get("reason") or "")
            prefix = f"{wp_id}: " if wp_id else ""
            tail = f" \u2014 {reason}" if reason else ""
            return _bounded(f"{prefix}{req} -> {eff}{clamped}{tail}")
        if ev.get("category"):
            return _bounded(ev["category"])
        return _bounded(str(ev.get("gate") or ev.get("kind") or "gate"))
    if kind == "prompt":
        if str(ev.get("kind") or "") == "context_inspector":
            inc = ev.get("included")
            omi = ev.get("omitted")
            n_inc = len(inc) if isinstance(inc, (list, tuple)) else 0
            n_omi = len(omi) if isinstance(omi, (list, tuple)) else 0
            return _bounded(f"context inspector: {n_inc} included, {n_omi} omitted")
        text = f"{_as_int(ev.get('section_count'))} sections"
        if ev.get("router_backend"):
            text += f" \u00b7 router {ev['router_backend']}"
        return _bounded(text)
    if kind == "compaction":
        return _bounded(str(ev.get("field") or ev.get("kind") or "compaction"))
    return ""


_HIDDEN_REASONING_KEYS = frozenset({
    "reasoning", "thinking", "thought", "chain_of_thought", "hidden_reasoning",
})


def _safe_context_inspector(raw: Any) -> dict[str, Any]:
    if not raw:
        return {}
    if hasattr(raw, "to_dict") or isinstance(raw, dict):
        return context_manager_mod.build_context_inspector(raw, redact=True)
    return {}


def _span_payload(ev: dict) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, val in ev.items():
        if key in _EXCLUDED_PAYLOAD or str(key).strip().lower() in _HIDDEN_REASONING_KEYS:
            continue
        if key == "context_inspector" and (isinstance(val, dict) or hasattr(val, "to_dict")):
            out["context_inspector"] = _safe_context_inspector(val)
            continue
        safe_key = _redact_key(key)
        if isinstance(val, (list, dict)):
            out[safe_key] = _redact_payload(val)
        elif isinstance(val, (int, float, bool)) or val is None:
            out[safe_key] = val
        else:
            out[safe_key] = _redact(str(val))[:MAX_PAYLOAD_STR]
    # H3: surface the structured thinking-policy and semantic-routing telemetry
    # on the span itself, so the Execution Trace Inspector shows them per-span
    # (`cost`/`thinking_level` already flow through as scalar fields above).
    tp = _event_thinking_policy(ev)
    if tp:
        out["thinking_policy"] = tp
    routed = _event_routing(ev)
    if routed:
        block = {k: v for k, v in routed.items() if k != "thinking_policy"}
        if block:
            out["routing"] = block
    return out


def _tokens(ev: dict) -> tuple[int, int, int]:
    tin = _as_int(ev.get("tokens_in") or ev.get("prompt_tokens"))
    tout = _as_int(ev.get("tokens_out") or ev.get("completion_tokens"))
    cache = _as_int(ev.get("cache_read_tokens") or ev.get("cached_tokens"))
    return tin, tout, cache


def _explicit_duration_ms(ev: dict) -> float | None:
    for key in ("duration_ms", "elapsed_ms"):
        value = ev.get(key)
        if isinstance(value, (int, float)) and value is not None:
            return _as_float(value)
    seconds = ev.get("seconds")
    if isinstance(seconds, (int, float)) and seconds is not None:
        return _as_float(seconds) * 1000.0
    return None


def _total_ms(events) -> float:
    ts = [_as_float(e.get("t")) for e in events]
    if not ts:
        return 0.0
    return max(0.0, round((max(ts) - min(ts)) * 1000.0, 3))


def _kv_hit_pct(events) -> float:
    total_in = 0
    total_cache = 0
    for ev in events:
        if str(ev.get("kind") or "") not in ("call", "llm_start"):
            continue
        total_in += _as_int(ev.get("prompt_tokens") or ev.get("tokens_in"))
        total_cache += _as_int(ev.get("cached_tokens") or ev.get("cache_read_tokens"))
    if not total_in:
        return 0.0
    return round(total_cache / total_in * 100.0, 1)


def _model_provider(events, report=None) -> tuple[str, str]:
    model = ""
    provider = ""
    for ev in events:
        if str(ev.get("kind") or "") in ("call", "llm_start"):
            model = model or str(ev.get("model") or "")
            provider = provider or str(ev.get("provider") or "")
    if report is not None:
        model = model or str(report.model or "")
    return _redact(model)[:160], _redact(provider)[:160]


def _prompt_meta(report):
    """The trace's prompt metadata, single-sourced from
    `prompt_inspect.trace_metadata` and re-redacted through the full local
    pipeline (`safety.redact` + `security.redact_secrets_in_text`), preserving
    the exact `prompt_sections` / `schema_actions` / prefix shape the GUI and
    tests expect. Returns None when there is no report."""
    if report is None:
        return None
    meta = prompt_inspect.trace_metadata(report)
    sections = tuple({
        "name": _redact(str(s.get("name") or ""))[:120],
        "ordinal": int(s.get("ordinal") or 0),
        "token_count": s.get("token_count"),
        "count_method": _redact(str(s.get("count_method") or ""))[:80],
        "content_hash": str(s.get("content_hash") or "")[:16],
        "disposition": _redact(str(s.get("disposition") or ""))[:40],
    } for s in (meta.get("sections") or []))
    return {
        "prefix_hash": _redact(str(meta.get("prefix_hash") or ""))[:64],
        "prefix_boundary_idx": int(meta.get("prefix_boundary_idx")
                                   or _PREFIX_BOUNDARY_IDX),
        "sections": sections,
        "schema_actions": tuple(
            _redact(str(a))[:80] for a in (meta.get("schema_actions") or [])),
    }


def _event_thinking_policy(ev: dict) -> dict:
    """Extract a bounded, redacted thinking-policy record from an event, or {}."""
    ev_kind = str(ev.get("kind") or "")
    tp = ev.get("thinking_policy")
    if isinstance(tp, dict) and tp:
        raw = tp
    elif ev_kind in ("thinking_policy", "campaign_wp_thinking"):
        raw = ev
    else:
        return {}
    out: dict[str, Any] = {
        "requested_level": _redact(str(raw.get("requested_level") or ""))[:24],
        "effective_level": _redact(str(raw.get("effective_level") or ""))[:24],
        "clamped": bool(raw.get("clamped")),
        "reason": _redact(str(raw.get("reason") or ""))[:200],
        "source": _redact(str(raw.get("source") or ""))[:60],
        "directive": _redact(str(raw.get("directive") or ""))[:200],
        "allow_override": bool(raw.get("allow_override", True)),
    }
    if raw.get("wp_id"):
        out["wp_id"] = _redact(str(raw.get("wp_id")))[:40]
    if raw.get("max_thinking_level"):
        out["max_thinking_level"] = _redact(str(raw.get("max_thinking_level")))[:24]
    return out


def _event_routing(ev: dict) -> dict:
    """Routing telemetry carried as flat `router_*` scalars on a timeline event
    (a `prompt_report` event, or any event that routed a turn); {} otherwise."""
    tp = _event_thinking_policy(ev)
    if not (ev.get("router_backend") or ev.get("router_route")):
        return {"thinking_policy": tp} if tp else {}
    telemetry = {
        "router_backend": ev.get("router_backend"),
        "router_model": ev.get("router_model"),
        "router_confidence": ev.get("router_confidence"),
        "router_latency_ms": ev.get("router_latency_ms"),
        "router_fallback_reason": ev.get("router_fallback_reason"),
        "specialty": ev.get("router_specialty"),
    }
    if tp:
        telemetry["thinking_policy"] = tp
    return prompt_inspect.router_meta(hybrid_routing.routing_snapshot(
        telemetry, route=str(ev.get("router_route") or "")))


def _loop_meta(events) -> dict:
    """The run's execution-loop decision (WP-9801).

    The canonical `loop_selected` event Part A records carries `mode`,
    `rationale`, `signals`, `override_applied` and `fallback_from`; the latest
    one in the run wins. Bounded and redacted; {} when the run recorded none.
    """
    found: dict = {}
    for ev in events:
        if str(ev.get("kind") or "") != "loop_selected":
            continue
        try:
            raw = {k: v for k, v in ev.items() if k not in _EXCLUDED_PAYLOAD}
        except Exception:
            continue
        block = _redact_payload(raw) if raw else {}
        if block:
            found = block
    return found


def _routing_meta(events, report) -> dict:
    """The run's routing record: the latest routing-carrying event wins over
    the saved prompt report's block. Bounded and redacted; {} when no router
    ran."""
    found: dict = {}
    wp_decisions: list[dict] = []
    if report is not None and report.router:
        found = prompt_inspect.router_meta(report.router)
    for ev in events:
        block = _event_routing(ev)
        if block:
            if set(block) == {"thinking_policy"}:
                tp = block["thinking_policy"]
                if tp.get("wp_id"):
                    wp_decisions.append(tp)
                found["thinking_policy"] = tp
            else:
                if "thinking_policy" in found and "thinking_policy" not in block:
                    block["thinking_policy"] = found["thinking_policy"]
                found = block
    if wp_decisions:
        found["thinking_decisions"] = wp_decisions[-20:]
    return found


def _autopsy_span(result, run_key: str, root_id: str, index: int,
                  total_ms: float) -> TraceSpan:
    category = str(result.category or "unknown")
    steps = "; ".join(result.next_steps) if result.next_steps else category
    return TraceSpan(
        span_id=f"span-{index}",
        parent_id=root_id,
        turn_index=0,
        kind="autopsy",
        name=f"autopsy:{category}",
        start_ms=total_ms,
        duration_ms=0.0,
        status="error" if category != "unknown" else "ok",
        summary=_bounded(f"{category}: {steps}"),
        payload={"evidence": [_redact_payload(dict(e))
                              for e in result.evidence[:12]]},
    )


def _build_spans(events, result, run_key: str, meta: dict | None,
                 routing: dict | None = None) -> list[TraceSpan]:
    ordered = sorted(events, key=lambda e: (_as_float(e.get("t")),
                                            _as_int(e.get("seq"))))
    base_t = _as_float(ordered[0].get("t"))
    total_ms = _total_ms(ordered)
    root_id = "span-0"
    prefix_hash = meta["prefix_hash"] if meta else ""
    boundary = meta["prefix_boundary_idx"] if meta else _PREFIX_BOUNDARY_IDX

    root = TraceSpan(
        span_id=root_id,
        parent_id="",
        turn_index=0,
        kind="turn",
        name=f"turn:{_redact(run_key)[:120]}",
        start_ms=0.0,
        duration_ms=total_ms,
        status="error" if result.category != "unknown" else "ok",
        summary=_bounded(result.category),
        payload={"event_count": len(ordered),
                 **({"routing": routing} if routing else {})},
    )

    # Children in monotonic order, so each span's duration is the gap to the
    # next span (a clean waterfall), with the last using an explicit field.
    children: list[tuple[dict, str, str, float]] = []
    for ev in ordered:
        mapping = _SPAN_KINDS.get(str(ev.get("kind") or ""))
        if mapping is None:
            continue
        kind, _fallback = mapping
        name = _span_name(kind, ev)
        start_ms = round((_as_float(ev.get("t")) - base_t) * 1000.0, 3)
        children.append((ev, kind, name, start_ms))

    # Reserve one slot each for the root turn span and the autopsy span, then
    # cap only the middle (event-derived) spans BEFORE running secret redaction.
    child_cap = max(0, MAX_SPANS - 2)
    children = children[:child_cap]

    child_spans: list[TraceSpan] = []
    # WP-9009: a real incrementing `turn_index` per LLM turn (each `call` /
    # `llm_start` opens a new turn), instead of hardcoding every span to 0.
    turn_idx = 0
    for i, (ev, kind, name, start_ms) in enumerate(children):
        if str(ev.get("kind") or "") in ("call", "llm_start"):
            turn_idx += 1
        # WP-9009: honor an explicit duration on EVERY span, not just the last
        # one; only fall back to the gap-to-next / 0.0 when it is absent.
        explicit = _explicit_duration_ms(ev)
        if explicit is not None:
            duration_ms = explicit
        elif i + 1 < len(children):
            duration_ms = round(children[i + 1][3] - start_ms, 3)
        else:
            duration_ms = 0.0
        tin, tout, cache = _tokens(ev)
        child_spans.append(TraceSpan(
            span_id=f"span-{1 + i}",
            parent_id=root_id,
            turn_index=turn_idx,
            kind=kind,
            name=name,
            start_ms=start_ms,
            duration_ms=duration_ms,
            tokens_in=tin,
            tokens_out=tout,
            cache_read_tokens=cache,
            prefix_hash=prefix_hash,
            prefix_boundary_idx=boundary,
            status=_span_status(ev),
            summary=_span_summary(ev, kind),
            payload=_span_payload(ev),
        ))

    spans = [root] + child_spans
    spans.append(_autopsy_span(result, run_key, root_id, len(spans), total_ms))
    return spans


def _filter_spans(spans, search: str, kind_filter: str) -> list[TraceSpan]:
    q = str(search or "").strip().lower()
    kf = str(kind_filter or "").strip().lower()
    if not q and not kf:
        return spans
    out: list[TraceSpan] = []
    for span in spans:
        if kf and span.kind != kf:
            continue
        if q:
            hay = (f"{span.kind} {span.name} {span.summary} {span.span_id} "
                   f"{span.parent_id} {json.dumps(span.payload, default=str)}"
                   ).lower()
            if q not in hay:
                continue
        out.append(span)
    return out


# ---------------------------------------------------------------------------
# public API
# ---------------------------------------------------------------------------

def _normalize_workspace_revision(raw: Any) -> dict[str, Any] | str | None:
    if raw is None or raw == "":
        return None
    if hasattr(raw, "to_dict") and callable(raw.to_dict):
        try:
            raw = raw.to_dict()
        except Exception:
            raw = str(raw)
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return None
        if s.startswith("{") and s.endswith("}"):
            parsed: Any = None
            try:
                parsed = json.loads(s)
            except ValueError:
                try:
                    parsed = ast.literal_eval(s)
                except (ValueError, SyntaxError):
                    parsed = None
            if isinstance(parsed, dict):
                raw = parsed
            else:
                return _redact(s)[:120]
        else:
            return _redact(s)[:120]
    if isinstance(raw, dict):
        return {
            "index_generation": _as_int(raw.get("index_generation")),
            "git_head": _redact(str(raw.get("git_head") or ""))[:64],
            "mutation_seq": _as_int(raw.get("mutation_seq")),
        }
    return _redact(str(raw))[:120]


def _phase_timings(events) -> dict[str, float]:
    ordered = sorted(events, key=lambda e: (_as_float(e.get("t")),
                                            _as_int(e.get("seq"))))
    timings: dict[str, float] = {}
    for i, ev in enumerate(ordered):
        phase = _redact(str(ev.get("phase") or "")).strip()[:60]
        if not phase:
            continue
        explicit = _explicit_duration_ms(ev)
        if explicit is not None:
            dur = max(0.0, explicit)
        elif i + 1 < len(ordered):
            dur = max(0.0, (_as_float(ordered[i + 1].get("t"))
                            - _as_float(ev.get("t"))) * 1000.0)
        else:
            dur = 0.0
        timings[phase] = round(timings.get(phase, 0.0) + dur, 3)
    return timings


def _trace_identity_meta(events) -> tuple[str, int, dict[str, Any] | str | None, str]:
    root_task_id = ""
    attempt_id = 1
    workspace_revision: dict[str, Any] | str | None = None
    strategy_reason = ""
    for ev in events:
        if not root_task_id and ev.get("root_task_id"):
            root_task_id = _redact(str(ev.get("root_task_id") or "")).strip()[:120]
        raw_attempt = ev.get("attempt_id")
        if isinstance(raw_attempt, int) and not isinstance(raw_attempt, bool) and raw_attempt > 0:
            attempt_id = raw_attempt
        wr = _normalize_workspace_revision(ev.get("workspace_revision"))
        if wr is not None:
            workspace_revision = wr
        if ev.get("strategy_reason"):
            strategy_reason = _redact(str(ev.get("strategy_reason") or "")).strip()[:200]
    return root_task_id, attempt_id, workspace_revision, strategy_reason


def _context_inspector_meta(events, raw_events=(), run_key: str = "") -> dict[str, Any]:
    """Extract and unconditionally redact the latest context inspector payload."""
    found: dict[str, Any] = {}
    rk = str(run_key or "")
    combined = list(events or ()) + [
        ev for ev in (raw_events or ())
        if isinstance(ev, dict)
        and (not rk or str(ev.get("session_id") or rk) == rk)
    ]
    for ev in combined:
        if not isinstance(ev, dict):
            continue
        raw = ev.get("context_inspector")
        if isinstance(raw, dict) and raw:
            found = _safe_context_inspector(raw)
        elif str(ev.get("kind") or "") == "context_inspector":
            candidate = {
                k: v for k, v in ev.items()
                if k not in _EXCLUDED_PAYLOAD and str(k).strip().lower() not in _HIDDEN_REASONING_KEYS
            }
            if candidate:
                found = _safe_context_inspector(candidate)
    return found


def build_execution_trace(root: Path, *, session_id: str = "",
                          run_id: str = "last", search: str = "",
                          kind_filter: str = "") -> ExecutionTrace:
    """Assemble a unified, redacted, searchable execution trace from
    `.pedacito/events/*.jsonl`, `.pedacito/prompt_reports/*.json`, and
    `autopsy.autopsy()`. Strictly read-only, zero LLM calls, all paths
    validated via `security.resolve_safe_path`."""
    root = Path(root).expanduser()
    events, run_key, started_at = autopsy_mod.timeline_events(root, run_id)
    result = autopsy_mod.autopsy(root, run_id)
    diag = _diagnose_run_file(root, str(run_key or ""), str(run_id or "last"))

    sess = str(session_id or "")
    run_sess = str(run_key or "")
    report = None
    if run_sess:
        report = prompt_inspect.latest_report(root, session_id=run_sess)
    if report is None and sess:
        report = prompt_inspect.latest_report(root, session_id=sess)

    meta = _prompt_meta(report)
    prefix_hash = meta["prefix_hash"] if meta else ""
    routing = _routing_meta(events, report)
    loop_meta = _loop_meta(events)

    # Every string field of the trace is redacted/bounded, including the
    # session/run-id fallbacks (which can carry a caller-supplied value when no
    # log matches) and the autopsy category/next steps.
    session_id_out = _redact(str(run_sess or sess))[:200]
    run_id_out = _redact(str(run_key or run_id or "last"))[:200]
    category_out = _redact(str(result.category or "unknown"))[:60]
    next_steps_out = tuple(_redact(str(step))[:80]
                           for step in result.next_steps)
    first_kind = getattr(result, "first_useful_action_kind", None)
    first_s = getattr(result, "first_useful_action_s", None)
    first_useful = (
        {"t_s": first_s, "kind": _redact(str(first_kind))[:40]}
        if first_kind is not None
        else None
    )
    cache_measured = getattr(result, "cache_hit_measured", None)
    cache_source = _redact(str(getattr(result, "cache_hit_source", "unknown") or "unknown"))[:20]
    diagnostic_record: dict[str, Any] = {}
    try:
        builder = getattr(autopsy_mod, "build_diagnostic_record", None)
        if builder is not None:
            diagnostic_record = _redact_diagnostic_record(dict(builder(
                root, str(run_id or "last"), cfg=None, timeline_limit=40)))
    except Exception:
        diagnostic_record = {}

    if not events:
        return ExecutionTrace(
            version=TRACE_SCHEMA_VERSION,
            session_id=session_id_out,
            run_id=run_id_out,
            model="", provider="", started_at=0.0, total_duration_ms=0.0,
            kv_cache_hit_pct=0.0, prefix_hash=prefix_hash,
            autopsy_category=category_out,
            autopsy_next_steps=next_steps_out,
            prompt_sections=meta["sections"] if meta else (),
            schema_actions=meta["schema_actions"] if meta else (),
            spans=(),
            routing=routing,
            loop=loop_meta,
            malformed_records=diag.malformed_records,
            truncated_records=diag.truncated_records,
            total_lines=diag.total_lines,
            incomplete=diag.incomplete,
            first_useful_action=first_useful,
            cache_hit_measured=cache_measured,
            cache_hit_source=cache_source,
            diagnostic_record=diagnostic_record,
        )

    spans = _filter_spans(_build_spans(events, result, run_key, meta, routing),
                          search, kind_filter)
    model, provider = _model_provider(events, report)
    root_task_id, attempt_id, workspace_revision, strategy_reason = _trace_identity_meta(events)
    return ExecutionTrace(
        version=TRACE_SCHEMA_VERSION,
        session_id=session_id_out,
        run_id=run_id_out,
        model=model,
        provider=provider,
        started_at=started_at,
        total_duration_ms=_total_ms(events),
        kv_cache_hit_pct=_kv_hit_pct(events),
        prefix_hash=prefix_hash,
        autopsy_category=category_out,
        autopsy_next_steps=next_steps_out,
        prompt_sections=meta["sections"] if meta else (),
        schema_actions=meta["schema_actions"] if meta else (),
        spans=tuple(spans),
        routing=routing,
        loop=loop_meta,
        malformed_records=diag.malformed_records,
        truncated_records=diag.truncated_records,
        total_lines=diag.total_lines,
        incomplete=diag.incomplete,
        root_task_id=root_task_id,
        attempt_id=attempt_id,
        workspace_revision=workspace_revision,
        strategy_reason=strategy_reason,
        phase_timings=_phase_timings(events),
        first_useful_action=first_useful,
        cache_hit_measured=cache_measured,
        cache_hit_source=cache_source,
        context_inspector=_context_inspector_meta(events, diag, str(run_key or "")),
        diagnostic_record=diagnostic_record,
    )


def _run_category(evs: list[dict]) -> str:
    return autopsy_mod._classify_events(evs, "").category


def list_trace_runs(root: Path, *, session_id: str = "",
                    limit: int = 30) -> list[dict[str, Any]]:
    """Newest-first runs (one per session id / log-file stem) for the trace
    picker, scoped to `session_id` when given. Read-only; every path resolved
    through `security.resolve_safe_path`, so escaping symlinks are skipped."""
    root = Path(root).expanduser()
    limit = max(1, min(_as_int(limit) or 30, 200))
    try:
        directory = security.resolve_safe_path(
            root, f".pedacito/{events_mod.EVENT_DIR}")
    except (security.SecurityError, OSError, ValueError):
        return []
    if not directory.is_dir():
        return []
    try:
        files = sorted(directory.glob("*.jsonl"),
                       key=lambda p: p.name, reverse=True)
    except OSError:
        return []

    runs: list[dict[str, Any]] = []
    seen: set[str] = set()
    for path in files[:_MAX_EVENT_FILES]:
        rel = f".pedacito/{events_mod.EVENT_DIR}/{path.name}"
        try:
            safe = security.resolve_safe_path(root, rel)
        except (security.SecurityError, OSError, ValueError):
            continue
        evs = _read_events(safe)
        if not evs:
            continue
        order: list[str] = []
        groups: dict[str, list[dict]] = {}
        for ev in evs:
            key = str(ev.get("session_id") or path.stem)
            if key not in groups:
                groups[key] = []
                order.append(key)
            groups[key].append(ev)
        for key in reversed(order):
            group = groups[key]
            if session_id and key != session_id:
                continue
            if key in seen:
                continue
            seen.add(key)
            model, provider = _model_provider(group)
            runs.append({
                "run_id": _redact(key)[:200],
                "session_id": _redact(key)[:200],
                "started_at": _file_started_at(safe),
                "event_count": len(group),
                "model": model,
                "provider": provider,
                "autopsy_category": _redact(_run_category(group))[:60],
                "malformed_records": evs.malformed_records,
                "truncated_records": evs.truncated_records,
                "malformed_count": evs.malformed_records,
                "truncated_count": evs.truncated_records,
                "total_lines": evs.total_lines,
                "incomplete": bool(evs.incomplete),
            })
            if len(runs) >= limit:
                break
        if len(runs) >= limit:
            break
    return runs


def scan_event_log_diagnostics(root: Path, limit: int = 30) -> dict[str, Any]:
    """Aggregate W088 JSONL diagnostics across the event files `list_trace_runs`
    would inspect (bounded, read-only, path-contained)."""
    root = Path(root).expanduser()
    malformed = truncated = total_lines = 0
    try:
        directory = security.resolve_safe_path(
            root, f".pedacito/{events_mod.EVENT_DIR}")
        if not directory.is_dir():
            return {"malformed_records": 0, "malformed_count": 0,
                    "truncated_records": 0, "truncated_count": 0,
                    "total_lines": 0, "incomplete": False}
        files = sorted(directory.glob("*.jsonl"),
                       key=lambda p: p.name, reverse=True)[:_MAX_EVENT_FILES]
    except (security.SecurityError, OSError, ValueError):
        return {"malformed_records": 0, "malformed_count": 0,
                "truncated_records": 0, "truncated_count": 0,
                "total_lines": 0, "incomplete": False}
    for path in files:
        rel = f".pedacito/{events_mod.EVENT_DIR}/{path.name}"
        try:
            safe = security.resolve_safe_path(root, rel)
        except (security.SecurityError, OSError, ValueError):
            continue
        diag = _read_events(safe)
        malformed += diag.malformed_records
        truncated += diag.truncated_records
        total_lines += diag.total_lines
    return {
        "malformed_records": malformed, "malformed_count": malformed,
        "truncated_records": truncated, "truncated_count": truncated,
        "total_lines": total_lines, "incomplete": bool(malformed or truncated),
    }


def _span_to_dict(span: TraceSpan) -> dict[str, Any]:
    return {
        "span_id": span.span_id,
        "parent_id": span.parent_id,
        "turn_index": span.turn_index,
        "kind": span.kind,
        "name": span.name,
        "start_ms": span.start_ms,
        "duration_ms": span.duration_ms,
        "tokens_in": span.tokens_in,
        "tokens_out": span.tokens_out,
        "cache_read_tokens": span.cache_read_tokens,
        "prefix_hash": span.prefix_hash,
        "prefix_boundary_idx": span.prefix_boundary_idx,
        "status": span.status,
        "summary": span.summary,
        "payload": span.payload,
    }


def trace_to_dict(trace: ExecutionTrace) -> dict[str, Any]:
    """JSON-ready, fully redacted form of an execution trace."""
    return {
        "version": trace.version,
        "session_id": trace.session_id,
        "run_id": trace.run_id,
        "model": trace.model,
        "provider": trace.provider,
        "started_at": trace.started_at,
        "total_duration_ms": trace.total_duration_ms,
        "kv_cache_hit_pct": trace.kv_cache_hit_pct,
        "prefix_hash": trace.prefix_hash,
        "autopsy_category": trace.autopsy_category,
        "autopsy_next_steps": list(trace.autopsy_next_steps),
        "prompt_sections": list(trace.prompt_sections),
        "schema_actions": list(trace.schema_actions),
        "routing": dict(trace.routing),
        "loop": dict(getattr(trace, "loop", None) or {}),
        "spans": [_span_to_dict(s) for s in trace.spans],
        "malformed_records": int(getattr(trace, "malformed_records", 0) or 0),
        "truncated_records": int(getattr(trace, "truncated_records", 0) or 0),
        "malformed_count": int(getattr(trace, "malformed_records", 0) or 0),
        "truncated_count": int(getattr(trace, "truncated_records", 0) or 0),
        "total_lines": int(getattr(trace, "total_lines", 0) or 0),
        "incomplete": bool(getattr(trace, "incomplete", False)
                           or getattr(trace, "malformed_records", 0)
                           or getattr(trace, "truncated_records", 0)),
        "root_task_id": getattr(trace, "root_task_id", "") or "",
        "attempt_id": int(getattr(trace, "attempt_id", 1) or 1),
        "workspace_revision": getattr(trace, "workspace_revision", None),
        "strategy_reason": getattr(trace, "strategy_reason", "") or "",
        "phase_timings": dict(getattr(trace, "phase_timings", None) or {}),
        "first_useful_action": getattr(trace, "first_useful_action", None),
        "cache_hit_measured": getattr(trace, "cache_hit_measured", None),
        "cache_hit_source": getattr(trace, "cache_hit_source", "unknown") or "unknown",
        "context_inspector": _safe_context_inspector(getattr(trace, "context_inspector", None)),
        "diagnostic_record": dict(getattr(trace, "diagnostic_record", None) or {}),
        "diagnostic": dict(getattr(trace, "diagnostic_record", None) or {}),
    }
