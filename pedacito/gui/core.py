"""Shared state for the GUI server: the event bus, terminal capture, the chat
transcript, the staged review, and the live permission broker (a gated tool
call pauses its worker until the browser modal answers).

Locking: every read or write of `STATE` fields goes through `STATE.lock` (an
RLock), held only around state mutations -- never around model or filesystem
work. Workers snapshot what they need, work unlocked, then swap results in.

Events reach the browser over Server-Sent Events (`Bus`). The chat transcript
and terminal text are also kept here, so a reloaded page rebuilds itself from
`snapshot()` and then follows the stream from the sequence number it holds.
"""

from __future__ import annotations

import contextlib
import copy
import hashlib
import json
import logging
import os
import queue
import re
import sqlite3
import sys
import threading
import time
import tomllib
import uuid
from collections import deque
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from .. import checkpoints, config as config_mod
from .. import fileio
from .. import i18n
from .. import isolation as _isolation
from .. import review as review_mod
from .. import safety, security, session_ctx, themes as themes_mod, workspace
from .. import update as update_mod
from ..config import USER_CONFIG
from ..events import cache_hit_ratio

logger = logging.getLogger(__name__)
_GUI_CORE_ERRORS = (
    OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError,
    ImportError, sqlite3.Error,
)

RECENT_FILE = USER_CONFIG.parent / "gui_recent.json"
MAX_RECENT = 8
# (mtime_ns, size) -> recent list, so the /api/state poll never re-reads the
# recents file; `remember_recent` refreshes it after a write.
_recent_cache: tuple | None = None
_recent_lock = threading.Lock()
MAX_MESSAGES = 600
MAX_TERM_CHARS = 200_000
# Live reasoning/content buffers for the stream drawer: keep the newest tail
# only, so a runaway generation cannot grow process memory without bound.
MAX_LIVE_CHARS = 200_000
# The `?lite=1` status poll ships only this newest tail of the live buffers;
# the drawer shows less than this, so the poll stays small during long runs.
MAX_LITE_LIVE_CHARS = 32_768


def apply_thinking_override(cfg: Any, level: str | None) -> None:
    """Apply a per-tab canonical thinking level onto ``cfg`` in memory."""
    if cfg is None or level is None:
        return
    eff = str(level).strip().lower()
    if not eff:
        return
    cfg.thinking_level = eff
    cfg.disable_thinking = (eff == "off")
    cfg.reasoning_effort = (
        "max" if eff == "xhigh" else ("default" if eff == "on" else eff)
    )
    sources = getattr(cfg, "sources", None)
    if isinstance(sources, dict):
        sources["thinking_level"] = "GUI Thinking selector"
        sources["disable_thinking"] = "GUI Thinking selector"
        sources["reasoning_effort"] = "GUI Thinking selector"
    # H3: an explicit non-default thinking level is a user decision the
    # routine-task auto-recommender (`resolve_orchestrator_thinking`) must not
    # silently override. Selecting a concrete level disables the orchestrator
    # override for this config; selecting "default" re-enables its own policy.
    try:
        cfg.allow_orchestrator_thinking_override = (eff == "default")
    except (AttributeError, TypeError):
        pass


def thinking_status_fields(cfg: Any) -> dict[str, Any]:
    """Pure in-memory thinking capability & active-level payload for status APIs."""
    from .. import thinking as thinking_mod
    from ..llm import thinking_wire

    if cfg is None:
        spec = thinking_mod.ThinkingSpec(mode="none")
        return {
            "thinking_level": "default",
            "thinking_effective": "default",
            "max_thinking_level": "high",
            "allow_orchestrator_thinking_override": True,
            "thinking_spec": {
                "mode": spec.mode,
                "levels": list(spec.levels),
                "options": list(spec.dropdown_options()),
                "default": spec.default,
                "supports_thinking": bool(spec.supports_thinking),
                "supports_off": bool(spec.supports_off),
                "wire_hint": spec.wire_hint,
                "ui_hint": spec.ui_hint,
                "verified": bool(spec.verified),
                "source": spec.source,
            },
            "disable_thinking": False,
            "reasoning_effort": "default",
            "reasoning_capable": False,
        }

    raw_model = str(getattr(cfg, "model", "") or "")
    clean_model, _ = thinking_mod.parse_inline_thinking(raw_model)
    model_id = clean_model or raw_model
    card = getattr(cfg, "_card", None)
    spec = thinking_mod.resolve_thinking_spec(
        model_id,
        base_url=str(getattr(cfg, "base_url", "") or ""),
        provider=str(getattr(cfg, "provider", "") or ""),
        server_kind=str(getattr(cfg, "server_kind", "") or ""),
        model_card=card if isinstance(card, dict) else None,
        cfg=cfg,
    )
    ceiling = thinking_mod.max_thinking_ceiling(cfg) or "high"
    requested = thinking_wire.resolve_requested_thinking_level(cfg)
    if requested == "default":
        effective = "default"
    elif spec.mode == "none" or not spec.supports_thinking:
        effective = "default" if requested == "default" else "off"
    else:
        effective = spec.clamp_level(requested, max_level=ceiling)

    raw_tl = thinking_mod.normalize_level(getattr(cfg, "thinking_level", "default"))
    if raw_tl in thinking_mod.CANONICAL_THINKING_LEVELS:
        cfg_level = raw_tl
    elif bool(getattr(cfg, "disable_thinking", False)):
        cfg_level = "off"
    else:
        raw_re = thinking_mod.normalize_level(
            getattr(cfg, "reasoning_effort", "default")
        )
        cfg_level = (
            raw_re if raw_re in thinking_mod.CANONICAL_THINKING_LEVELS else "default"
        )

    hint_level = (
        spec.levels[0]
        if requested == "default" and spec.levels and not spec.ui_hint
        else (effective if effective != "default" else requested)
    )
    wire = thinking_wire.build_thinking_wire_for_cfg(
        cfg, level=hint_level, spec=spec
    )
    ui_hint = str(spec.ui_hint or wire.ui_hint or "")

    raw_effort = str(getattr(cfg, "reasoning_effort", "default") or "default")
    if raw_effort == "default" and cfg_level in ("off", "low", "medium", "high"):
        compat_effort = cfg_level
    elif raw_effort == "default" and cfg_level == "xhigh":
        compat_effort = "max"
    else:
        compat_effort = raw_effort

    compat_disable = bool(getattr(cfg, "disable_thinking", False)) or (
        cfg_level == "off"
    )
    return {
        "thinking_level": cfg_level,
        "thinking_effective": effective,
        "max_thinking_level": ceiling,
        "allow_orchestrator_thinking_override": bool(
            getattr(cfg, "allow_orchestrator_thinking_override", True)
        ),
        "thinking_spec": {
            "mode": spec.mode,
            "levels": list(spec.levels),
            "options": list(spec.dropdown_options()),
            "default": spec.default,
            "supports_thinking": bool(spec.supports_thinking),
            "supports_off": bool(spec.supports_off),
            "wire_hint": spec.wire_hint,
            "ui_hint": ui_hint,
            "verified": bool(spec.verified),
            "source": spec.source,
        },
        "disable_thinking": compat_disable,
        "reasoning_effort": compat_effort,
        "reasoning_capable": bool(
            spec.supports_thinking
            or config_mod.is_local_moe(cfg)
            or compat_effort in ("low", "medium", "high")
        ),
    }


def _budget_mode_for_cfg(cfg) -> str:
    """Canonical GUI budget mode: strict vs advisory (or uncapped)."""
    if cfg is None:
        return "uncapped"
    if bool(getattr(cfg, "strict_cost_budget", False)):
        return "strict"
    try:
        cap = float(getattr(cfg, "max_cost", 0.0) or 0.0)
        daily = float(getattr(cfg, "daily_max_cost", 0.0) or 0.0)
    except (TypeError, ValueError):
        cap = daily = 0.0
    if daily > 0.0:
        return "strict"
    return "advisory" if cap > 0.0 else "uncapped"


def usage_summary_projection(report: Any) -> dict | None:
    """Build a bounded, redacted compact report on a worker/refresh path.

    Once built, state polls only deep-copy the ``compact`` object.  Attempt
    rows and immutable adjustments always require the authorized detail route.
    """
    if not isinstance(report, dict):
        return None
    if report.get("compact") is True:
        return copy.deepcopy(report)
    # Apply the frozen public allowlist/scrubber before caching anything.
    from .. import usage_reporting as ur
    public = json.loads(ur.export_usage_json(report))
    detail = public.get("detail") if isinstance(public.get("detail"), dict) else {}
    rollups = {}
    for name, buckets in (detail.get("rollups") or {}).items():
        if not isinstance(buckets, dict):
            continue
        rollups[name] = {key: copy.deepcopy(value)
                         for key, value in sorted(buckets.items())[:50]}
    lineage = copy.deepcopy(detail.get("lineage") or {})
    for key, value in list(lineage.items()):
        if isinstance(value, list):
            lineage[key] = value[:100]
    comparison = public.get("statement_comparison")
    comparison_summary = None
    if isinstance(comparison, dict):
        comparison_summary = {
            key: len(comparison.get(key) or [])
            for key in ("matched", "differing", "unmatched_ledger", "account_only")
        }
        comparison_summary["totals_micro_usd"] = copy.deepcopy(
            comparison.get("totals_micro_usd") or {})
    corrections = detail.get("corrections")
    if not isinstance(corrections, int):
        corrections = len(detail.get("adjustments") or [])
    return {
        "compact": True,
        "contract": public.get("contract"),
        "schema_version": public.get("schema_version"),
        "identity": copy.deepcopy(public.get("identity") or {}),
        "coverage": copy.deepcopy(public.get("coverage") or {}),
        "summary": copy.deepcopy(public.get("summary") or {}),
        "detail": {
            "corrections": corrections,
            "unique_attempt_rows": len(detail.get("attempts") or []),
            "own": copy.deepcopy(detail.get("own") or {}),
            "inclusive": copy.deepcopy(detail.get("inclusive") or {}),
            "unattributed": copy.deepcopy((detail.get("unattributed") or [])[:100]),
            "rollups": rollups,
            "lineage": lineage,
        },
        "rule_counters": copy.deepcopy(public.get("rule_counters") or {}),
        "headroom": copy.deepcopy(public.get("headroom") or {}),
        "statement_comparison": comparison_summary,
        "warnings": list(public.get("warnings") or [])[:50],
        "evidence_source": report.get("evidence_source"),
        "legacy_incomplete": report.get("legacy_incomplete"),
        "complete": report.get("complete"),
    }


def _legacy_cost_display(amount: float, stats: dict) -> str:
    """Evidence-aware fallback for legacy in-memory numeric statistics."""
    missing = int(stats.get("usage_missing_calls") or 0)
    partial = int(stats.get("usage_partial_calls") or 0)
    complete = int(stats.get("usage_complete_calls") or 0)
    calls = int(stats.get("calls") or 0)
    value = f"${max(0.0, float(amount or 0.0)):.6f}"
    if missing and not complete and not partial and amount <= 0:
        return "unknown"
    if missing or partial:
        return f"at least {value} [provisional]"
    if complete and amount == 0:
        return "$0.000000 [confirmed zero]"
    if amount > 0 and complete:
        return f"{value} [calculated]"
    if amount > 0:
        return f"{value} [provisional]"
    return "unknown" if not calls else "$0.000000 [provisional]"


def cost_state_fields(client, *, cached_report: Any = None) -> dict:
    """Pure in-memory cache-TTL and evidence telemetry for ``/api/state``.

    Never reads disk and never calls a model: the GUI polls this once a second.
    WP-9619 reports are supplied by the job's completion/refresh path; this
    function only reads the already cached object (WP-8006/WP-9619).
    """
    if client is None and cached_report is None:
        return {"cache_ttl": None, "session_cost_usd": 0.0,
                "subagent_cost_usd": 0.0, "session_cost_display": "unknown",
                "subagent_cost_display": "unknown", "usage_evidence": None}
    try:
        tel = client.telemetry() if client is not None else {}
    except (AttributeError, TypeError, ValueError, RuntimeError) as exc:
        logger.debug("Could not read client telemetry: %s", exc)
        tel = {}
    if not isinstance(tel, dict):
        tel = {}
    stats = tel.get("stats") if isinstance(tel.get("stats"), dict) else {}
    if not stats and client is not None:
        candidate = getattr(client, "stats", None)
        stats = dict(candidate) if isinstance(candidate, dict) else {}
    ttl = tel.get("cache_ttl")
    session_cost = float(tel.get("session_cost_usd", stats.get("cost", 0.0))
                         or 0.0)
    subagent_cost = float(tel.get("subagent_cost_usd", 0.0) or 0.0)
    report = cached_report
    if report is None and client is not None:
        report = getattr(client, "_wp9619_usage_report", None)
    projected = usage_summary_projection(report)
    known = ((report or {}).get("summary") or {}).get("known_cost") or {}
    session_display = _legacy_cost_display(session_cost, stats)
    if isinstance(known, dict) and known.get("amount_micro_usd") is not None:
        micro = int(known.get("amount_micro_usd") or 0)
        coverage = (report or {}).get("coverage") or {}
        incomplete = bool(coverage.get("missing") or coverage.get("partial"))
        settled = int(known.get("settled_attempts") or 0)
        complete = int(coverage.get("complete") or 0)
        if micro == 0 and settled > 0 and complete > 0 and not incomplete:
            session_display = "$0.000000 [confirmed zero]"
        elif micro == 0 and settled == 0:
            session_display = "unknown"
        else:
            source = str(known.get("source") or "calculated")
            label = "calculated" if "calculated" in source else "reported"
            prefix = "at least " if incomplete or not complete else ""
            session_display = f"{prefix}${micro / 1_000_000:.6f} [{label}]"
    return {
        "cache_ttl": dict(ttl) if isinstance(ttl, dict) else None,
        # Legacy numeric fields remain for older consumers; new views use the
        # explicit display/evidence fields and never infer confirmed zero.
        "session_cost_usd": round(session_cost, 6),
        "subagent_cost_usd": round(subagent_cost, 6),
        "session_cost_display": session_display,
        "subagent_cost_display": _legacy_cost_display(subagent_cost, {
            **stats, "calls": int((stats.get("by_site") or {}).get(
                "subagent", {}).get("calls", 0) or 0)
            if isinstance(stats.get("by_site"), dict) else 0,
        }),
        "usage_evidence": projected,
    }


# Cap for the upgrade drawer's subprocess output (pedacito.update): keep the
# newest tail so a chatty pip/pipx cannot grow process memory without bound.
MAX_UPDATE_OUTPUT = 100_000
QUESTION_TIMEOUT = 900.0
# How long a gated tool call waits for a human answer before the run is
# allowed to continue with a clean denial (the modal never leaves a worker
# hanging forever -- an unattended server must not freeze a job).
PERMISSION_TIMEOUT = 120.0

# Busy-session prompt queue (WP-5403): the ceiling on queued follow-up prompts
# a session may hold while its job is running. Each item is small, so this is a
# hard user-facing limit, not a memory guard.
MAX_QUEUED_PROMPTS = 20


class QueueFullError(ValueError):
    """Raised when a prompt queue is already at ``MAX_QUEUED_PROMPTS``."""


_ACTIVE_SUBAGENT_STATUSES = frozenset({
    "running", "starting", "swapping", "pending",
})

# WP-91103A: the subagent card vocabularies. A card in a TERMINAL status must
# never keep a "running" badge or a Cancel action; an interrupted/cancelled
# child reports that honestly instead of looking alive forever.
SUBAGENT_TERMINAL_STATUSES = frozenset({
    "done", "failed", "interrupted", "cancelled",
})
_SUBAGENT_TERMINAL_ALIASES = {
    "ok": "done", "done": "done", "success": "done", "succeeded": "done",
    "complete": "done", "completed": "done", "passed": "done",
    "failed": "failed", "fail": "failed", "error": "failed",
    "timeout": "failed", "timed_out": "failed", "timeout_kill": "failed",
    "cancelled": "cancelled", "canceled": "cancelled", "stopped": "cancelled",
    "interrupted": "interrupted", "aborted": "interrupted",
}


def normalize_subagent_status(kind: str, fields: Any) -> str:
    """The honest GUI status for one subagent event (WP-91103A).

    ``kind`` is the harness event (`subagent_start`/`subagent_step`/
    `subagent_finished`/`subagent_failed`); ``fields`` its payload. A finished
    or failed event always yields a terminal status, so a card can never be
    stranded on "running" after the child actually ended.
    """
    f = fields if isinstance(fields, dict) else {}
    raw = str(f.get("status") or "").strip().lower()
    mapped = _SUBAGENT_TERMINAL_ALIASES.get(raw, "")
    if str(kind or "") == "subagent_failed":
        return "failed"
    if str(kind or "") == "subagent_finished":
        if mapped:
            return mapped
        if f.get("cancelled") or f.get("interrupted"):
            return "interrupted"
        return "done" if f.get("ok", True) is not False else "failed"
    return mapped or "running"


_CANONICAL_SESSION_STATUSES = frozenset({
    "running",
    "waiting_subagent",
    "waiting_permission",
    "waiting_review",
    "paused_rate_limit",
    "done",
    "stopped",
    "failed",
    "idle",
})

_SESSION_STATUS_ALIASES = {
    "cancelled": "stopped",
    "canceled": "stopped",
    "stop": "stopped",
    "error": "failed",
    "errored": "failed",
    "fail": "failed",
    "complete": "done",
    "completed": "done",
    "success": "done",
    "ok": "done",
}


def normalize_session_status(raw: str | None) -> str:
    """Normalize a session or subagent status string to one of the canonical
    session status states, defaulting to ``'idle'``."""
    s = str(raw or "").strip().lower()
    if s in _CANONICAL_SESSION_STATUSES:
        return s
    if s in _SESSION_STATUS_ALIASES:
        return _SESSION_STATUS_ALIASES[s]
    return "idle"


def _redact_queue_text(text) -> str:
    """Redact one queued prompt before it is serialised, logged or emitted.

    The in-memory queue keeps the user's raw intent; every copy that leaves the
    process (SSE event, JSON response, log line) passes through this first.
    """
    try:
        return security.redact_secrets_in_text(safety.redact(str(text or "")))
    except (OSError, ValueError, TypeError, RuntimeError, ImportError) as exc:
        logger.debug("Could not redact GUI text: %s", exc)
        return str(text or "")


def _scrub_thread_text(text, root=None) -> str:
    """Secret-only scrub for a persisted thread message (SEC-05, WP-9704).

    `safety.redact_secrets_only` runs `safety.redact` +
    `security.redact_secrets_in_text`, so a persisted message can never leak a
    provider token, private key or high-entropy assignment into
    `.pedacito/gui/threads/`, while the user's own filesystem paths stay
    readable and searchable locally.
    """
    try:
        return safety.redact_secrets_only(str(text or ""), root=root)
    except (OSError, ValueError, TypeError, RuntimeError, ImportError) as exc:
        logger.debug("Could not scrub GUI thread text: %s", exc)
        # Fail closed: a scrubber failure must never persist raw text.
        try:
            return safety.redact(str(text or ""))
        except (OSError, ValueError, TypeError, RuntimeError, ImportError):
            return safety._REDACTED


def _scrub_thread_text_cached(text, root, cache):
    """`_scrub_thread_text` with a per-load memo for repeated keys/strings.

    Thread payloads carry many repeated field names and identical tool rows;
    scrubbing each occurrence separately made `load_thread_records` an
    O(messages x nested fields) regex pass. The memo is scoped to one load
    call so behavior (and secret scrubbing) is otherwise unchanged.
    """
    if cache is None:
        return _scrub_thread_text(text, root)
    key = str(text or "")
    hit = cache.get(key)
    if hit is not None:
        return hit
    out = _scrub_thread_text(key, root)
    cache[key] = out
    return out


def _scrub_thread_value(value, root=None, _cache=None):
    """Recursively scrub every string inside a persisted thread value."""
    if isinstance(value, str):
        return _scrub_thread_text_cached(value, root, _cache)
    if isinstance(value, dict):
        return {(_scrub_thread_text_cached(key, root, _cache)
                 if isinstance(key, str) else key):
                _scrub_thread_value(val, root, _cache)
                for key, val in value.items()}
    if isinstance(value, (list, tuple)):
        return [_scrub_thread_value(val, root, _cache) for val in value]
    return value


# Job kinds that drive the Engine V2 loop (and thus the activity telemetry).
RUN_KINDS = ("task", "explain", "auto", "new", "arena")
# WP-91101: internal boot jobs (project open, index build, server check) are
# infrastructure work, never chat runs. They may occupy the single job slot
# (`job.active` stays True) but must not mark the chat session as running.
INTERNAL_BOOT_KINDS = ("project", "index", "check", "open")
PROJECT_OPEN_PHASES = (
    "loading_config", "loading_index", "checking_git", "security_scan", "ready",
)
PROJECT_OPEN_LABELS = {
    "loading_config": "Loading configuration",
    "loading_index": "Loading index",
    "checking_git": "Checking Git and workspace",
    "security_scan": "Scanning workspace for secrets",
    "ready": "Project ready",
}


def is_internal_boot_kind(kind: Any) -> bool:
    """True for the infrastructure job kinds that are never chat runs."""
    return str(kind or "").strip().lower() in INTERNAL_BOOT_KINDS


def job_is_internal_boot(job: Any, state: Any = None) -> bool:
    """Whether a job is internal boot infrastructure (not an LLM chat run).

    Explicit kinds (`project`/`index`/`check`/`open`) are always internal
    boot. Other jobs are internal boot only when they have no model target at
    all; chat run kinds always resolve their model from the run config, so a
    freshly spawned task is never misclassified before its first call.
    """
    if job is None:
        return False
    kind = str(getattr(job, "kind", "") or "").strip().lower()
    if kind in INTERNAL_BOOT_KINDS:
        return True
    if getattr(job, "internal_boot", False) is True:
        return True
    # Chat run kinds are always interactive model runs, even before the route
    # resolves/populates `target_model` (and in project-less/scratchpad tests).
    if kind in RUN_KINDS or kind == "ask":
        return False
    # Other infrastructure kinds (calibrate/benchmark/campaign/...) are
    # internal boot only when they carry no model target at all.
    model = str(getattr(job, "target_model", "") or "").strip()
    if model:
        return False
    client = getattr(job, "client", None)
    ccfg = getattr(client, "cfg", None) if client is not None else None
    if str(getattr(ccfg, "model", "") or "").strip():
        return False
    return True
# Harness event kind -> the phase the ACTIVITY & PLAN panel should show.
EVENT_PHASE = {"step": "gather", "gather_done": "edit", "answer": "edit",
               "edit_intents": "edit", "incremental_edit": "edit",
               "verify": "verify", "tests": "verify",
               "rehydrate": "gather", "fold": "gather",
               "idle_compacted": "gather",
               "interleaved_turn": "edit", "tool_call": "gather",
               "tool_result": "gather", "edit_staged": "edit",
               "gate_error": "verify"}
# client.site -> phase, while a run is live (the call site is authoritative).
SITE_PHASE = {"gather": "gather", "compaction": "gather", "answer": "edit",
              "verify": "verify", "repair": "repair"}

# Chat threads live inside the project: <root>/.pedacito/gui/threads/<id>.json,
# one readable file per conversation, kept so the GUI can restore the last chat
# after a restart. A chat opened with no project (the How and New modes) lives
# in the per-user state folder instead: <USER_STATE_DIR>/threads/global/<id>.json
# (see config.USER_STATE_DIR). A fresh thread opens under a friendly local
# timestamp ("Nov 08, 09:20 PM"); once the first request lands, the title
# becomes that request (one line, short) -- no extra model call, and the title
# stays honest because it is literally what the user asked. A manual rename
# sets `title_custom`, and then no automatic update ever touches the name
# again.
THREADS_SUBPATH = Path(".pedacito") / "gui" / "threads"
GLOBAL_THREADS_SUBDIR = Path("threads") / "global"
THREAD_TITLE_CHARS = 48
THREAD_TITLE_FORMAT = "%b %d, %I:%M %p"
# A hand-typed rename is not truncated to a first-message title's 48 chars, but
# it still gets a sane ceiling (the switcher and the file both stay readable).
THREAD_RENAME_CHARS = 120
# Only this many most-recent threads load into memory per project; older files
# stay on disk untouched.
MAX_THREADS = 100

_THREAD_ID_RE = re.compile(r"\A[A-Za-z0-9_-]{1,64}\Z")


def threads_dir(root) -> Path:
    """Where this chat scope keeps its thread files: the project's
    `.pedacito/gui/threads/`, or the per-user `threads/global/` folder when
    no project is open (root is None)."""
    if root is None:
        return config_mod.USER_STATE_DIR / GLOBAL_THREADS_SUBDIR
    return Path(root) / THREADS_SUBPATH


def default_thread_title(when=None) -> str:
    """The name a brand-new conversation carries until its first prompt (or a
    rename): a clean local timestamp, like `Nov 08, 09:20 PM`."""
    return (when or datetime.now()).strftime(THREAD_TITLE_FORMAT)


_THREAD_VERBOSE_PREFIX_RE = re.compile(
    r"(?i)^(?:you\s+are\b|original\s+user\s+goal\b|current\s+task\b)"
)


def thread_title_from(text) -> str:
    """The auto-title for a conversation: its first request, one line, short.
    Strips verbose prompt/goal wrappers (and conversational boilerplate on long
    prompts) via ``session_store.clean_session_title`` while keeping short
    literal user phrasing intact. "" for nothing usable -- the caller then
    keeps the timestamp title."""
    from .. import session_store
    raw = str(text or "")
    collapse = re.sub(r"\s+", " ", raw).strip()
    if not collapse:
        return ""
    if (len(collapse) <= THREAD_TITLE_CHARS
            and not _THREAD_VERBOSE_PREFIX_RE.match(collapse)
            and "CURRENT TASK" not in raw.upper()):
        return collapse
    cleaned = session_store.clean_session_title(raw, max_len=0)
    if not cleaned:
        return ""
    if len(cleaned) <= THREAD_TITLE_CHARS:
        return cleaned
    return session_store.clean_session_title(
        cleaned, max_len=THREAD_TITLE_CHARS + 1)


_THREAD_MSG_EXTRA_KEYS = (
    "files", "outcome", "review_id", "detail", "qid", "answered", "answer",
    "kind", "hunks_accepted", "hunks_total", "clauses", "mode", "attachments",
    "level", "head", "results", "stats", "needs_index", "consolidated",
    "benchmark", "resolved_route", "route_badge", "site", "cancelled",
    "partial", "reasoning_text", "reasoning_ms", "tool_timeline", "subagents",
    "turn_id", "session_store_id",
)


def read_thread_file(path):
    """One thread JSON -> a normalized record, or None (with a warning) when
    the file is not a thread. A corrupt thread must never stop the GUI from
    opening the project."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        sys.stderr.write("[gui] ignoring thread %s: %s\n" % (path.name, exc))
        return None
    if not isinstance(data, dict):
        sys.stderr.write("[gui] ignoring thread %s: not an object\n" % path.name)
        return None
    tid = data.get("id")
    if not (isinstance(tid, str) and _THREAD_ID_RE.match(tid)):
        sys.stderr.write("[gui] ignoring thread %s: bad id\n" % path.name)
        return None
    raw_msgs = data.get("messages")
    if not isinstance(raw_msgs, list):
        sys.stderr.write("[gui] ignoring thread %s: bad messages\n" % path.name)
        return None
    scrub_cache: dict[str, str] = {}
    messages = []
    for i, m in enumerate(raw_msgs):
        if not isinstance(m, dict):
            continue
        try:
            ts = float(m.get("ts") or 0)
        except (TypeError, ValueError):
            ts = 0.0
        # the file stores {role, content, ts, ...}; the runtime transcript is
        # {id, role, text, time, ...}
        msg = {"id": i + 1, "role": str(m.get("role") or "user"),
               "text": _scrub_thread_text_cached(
                   str(m.get("content") if "content" in m
                       else m.get("text") or ""), None, scrub_cache),
               "time": ts}
        for k in _THREAD_MSG_EXTRA_KEYS:
            if k in m and m[k] is not None:
                msg[k] = _scrub_thread_value(m[k], _cache=scrub_cache)
        messages.append(msg)
    try:
        created = float(data.get("created_at") or 0)
        updated = float(data.get("updated_at") or created or 0)
    except (TypeError, ValueError):
        created = updated = time.time()
    title = _scrub_thread_text_cached(
        str(data.get("title") or "").strip() or default_thread_title(),
        None, scrub_cache)
    try:
        mirrored_max_id = int(data.get("mirrored_max_id") or 0)
    except (TypeError, ValueError):
        mirrored_max_id = 0
    last_turn_failure = data.get("last_turn_failure")
    if not isinstance(last_turn_failure, dict):
        last_turn_failure = None
    else:
        last_turn_failure = _scrub_thread_value(
            last_turn_failure, _cache=scrub_cache)
    return {"id": tid, "title": title, "created_at": created, "updated_at": updated,
            "profile": str(data.get("profile") or ""),
            "title_custom": bool(data.get("title_custom")),
            "session_store_id": str(data.get("session_store_id") or ""),
            "session_store_branch": str(data.get("session_store_branch") or ""),
            "mirrored_max_id": mirrored_max_id,
            "last_turn_failure": last_turn_failure,
            "review_ref": str(data.get("review_ref") or ""),
            "messages": messages}


_DELETED_STORE_LOCK = threading.Lock()
_DELETED_STORE_SESSIONS: dict[str, set[str]] = {}


def _norm_root_key(root) -> str:
    if root is None:
        return ""
    try:
        return str(Path(root).resolve())
    except OSError:
        return str(root)


def _mark_store_session_deleted(root, sid: str) -> None:
    sid = str(sid or "").strip()
    if not sid:
        return
    rk = _norm_root_key(root)
    with _DELETED_STORE_LOCK:
        bucket = _DELETED_STORE_SESSIONS.setdefault(rk, set())
        if len(bucket) >= 1024:
            bucket.clear()
        bucket.add(sid)


def _unmark_store_session_deleted(root, sid: str) -> None:
    sid = str(sid or "").strip()
    if not sid:
        return
    rk = _norm_root_key(root)
    with _DELETED_STORE_LOCK:
        bucket = _DELETED_STORE_SESSIONS.get(rk)
        if bucket is not None:
            bucket.discard(sid)


def _is_store_session_deleted(root, sid: str) -> bool:
    sid = str(sid or "").strip()
    if not sid:
        return False
    rk = _norm_root_key(root)
    with _DELETED_STORE_LOCK:
        return sid in (_DELETED_STORE_SESSIONS.get(rk) or ())


def _scan_thread_entries(root) -> list[tuple[int, Path]]:
    """Return `(mtime_ns, path)` pairs for thread JSONs, newest mtime first."""
    tdir = threads_dir(root)
    entries: list[tuple[int, Path]] = []
    try:
        with os.scandir(tdir) as it:
            for entry in it:
                if not entry.name.endswith(".json"):
                    continue
                try:
                    if entry.is_dir(follow_symlinks=False):
                        continue
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                entries.append((st.st_mtime_ns, Path(entry.path)))
    except OSError:
        return []
    entries.sort(key=lambda item: item[0], reverse=True)
    return entries


def load_thread_records(root):
    """The scope's saved threads, newest first, capped at MAX_THREADS. `root`
    None means the per-user project-less folder."""
    entries = _scan_thread_entries(root)
    if not entries:
        return []
    if len(entries) <= MAX_THREADS:
        records = [rec for rec in (read_thread_file(p) for _, p in entries) if rec]
        records.sort(key=lambda r: r["updated_at"], reverse=True)
        return records[:MAX_THREADS]
    # Sort by mtime descending before parsing JSONs so large thread archives
    # never parse hundreds of stale transcripts just to keep MAX_THREADS.
    records: list[dict] = []
    for _, p in entries:
        rec = read_thread_file(p)
        if rec is not None:
            records.append(rec)
            if len(records) >= MAX_THREADS:
                break
    records.sort(key=lambda r: r["updated_at"], reverse=True)
    return records[:MAX_THREADS]


def saved_thread_profile(root) -> str:
    """The most recently updated saved thread's profile for `root`, or "".

    Used to restore the thread's own profile on reopen (E-08); the caller must
    still verify the name exists in the loaded config (local-only policy: a
    local session is never silently switched to a hosted profile the thread
    did not explicitly choose)."""
    entries = _scan_thread_entries(root)
    if not entries:
        return ""
    # Read only the newest thread file (plus any coarse-mtime ties within 2s)
    # instead of parsing every thread JSON in the folder.
    top_mtime = entries[0][0]
    candidates: list[dict] = []
    for mtime_ns, p in entries:
        if candidates and (top_mtime - mtime_ns) > 2_000_000_000:
            break
        rec = read_thread_file(p)
        if rec is not None:
            candidates.append(rec)
            if len(candidates) >= 8:
                break
    if not candidates:
        return ""
    candidates.sort(key=lambda r: r["updated_at"], reverse=True)
    return str(candidates[0].get("profile") or "")


class Bus:
    """A bounded, replayable event stream. Each event gets an increasing `seq`
    (kept apart from payload fields such as a message `id`); a consumer asks
    for everything after the seq it has seen."""

    def __init__(self, cap: int = 4000):
        self._cond = threading.Condition()
        self._events: deque[dict] = deque(maxlen=cap)
        self.seq = 0
        self.closed = False

    def publish(self, type_: str, **data) -> int:
        with self._cond:
            self.seq += 1
            self._events.append({**data, "seq": self.seq, "type": type_})
            self._cond.notify_all()
            return self.seq

    def wait(self, after: int, timeout: float = 15.0) -> tuple[list[dict], bool]:
        """Events newer than `after`, blocking up to `timeout` seconds when
        there are none. The flag is True when `after` fell off the buffer or
        exceeds the current sequence (e.g., server restarted on the same port),
        so the consumer must resynchronise from a snapshot."""
        with self._cond:
            if after > self.seq:
                return [], True
            if not self.closed and self.seq <= after:
                self._cond.wait(timeout)
            if after > self.seq:
                return [], True
            if not self._events:
                return [], False
            oldest = self._events[0]["seq"]
            if after < oldest - 1:
                return [], True
            return [e for e in self._events if e["seq"] > after], False

    def close(self) -> None:
        with self._cond:
            self.closed = True
            self._cond.notify_all()


class Tee:
    """Stands in for sys.stdout/sys.stderr: everything still reaches the real
    stream (the terminal that launched the GUI) and also feeds the page's
    terminal pane."""

    def __init__(self, real, sink):
        self._real = real
        self._sink = sink

    def write(self, s):
        try:
            n = self._real.write(s)
        except (OSError, ValueError):
            n = len(s) if isinstance(s, str) else 0
        if isinstance(s, str) and s:
            try:
                self._sink(s)
            except (OSError, RuntimeError, ValueError, TypeError) as exc:
                logger.debug("GUI event sink failed: %s", exc)
                pass
        return n

    def flush(self):
        try:
            self._real.flush()
        except (OSError, ValueError):
            pass

    def __getattr__(self, name):
        return getattr(self._real, name)


def args_for(root_str: str, profile: str | None) -> SimpleNamespace:
    """Stand-in for the argparse Namespace that cli.py's _config/_matcher/
    _root/_refresh helpers expect."""
    return SimpleNamespace(
        paths=[root_str], root=root_str, config=None, profile=profile or None,
        exclude=[], include=[], ext=[], no_refs=False, no_gitignore=False,
        url=None, model=None, steps=None,
    )


def detect_index_meta(root) -> dict:
    """Describe the project index (count of files and chunks, modified time)
    without building the in-memory Index.  Reads fast ``COUNT(*)`` from
    ``.pedacito/index.db`` (closing the connection immediately).  Runs off the
    STATE lock; a missing or unreadable store is simply 'no index', since
    `jobs.open_project` still loads the full index later."""
    meta = {"indexed": False, "files": 0, "chunks": 0, "time": 0.0}
    if root is None:
        return meta
    root = Path(root)
    from .. import index_store
    db = root / index_store.INDEX_DIR / index_store.INDEX_DB_FILE
    if not db.exists():
        return meta
    try:
        with index_store.IndexStore(root, read_only=True) as store:
            stats = store.stats()
    except _GUI_CORE_ERRORS as exc:
        logger.debug("Could not read index-store stats for %s: %s", root, exc)
        return meta
    if not (stats.file_count or stats.chunk_count):
        return meta
    stamp = stats.updated_at
    if not stamp:
        try:
            stamp = db.stat().st_mtime
        except OSError:
            stamp = 0.0
    return {"indexed": True, "files": stats.file_count,
            "chunks": stats.chunk_count, "time": stamp}


def _index_file_count(idx, fallback=None) -> int:
    """Cheap file count for status/index_meta payloads.

    A real ``Index`` exposes a lock-free ``file_count``; test doubles and
    older index-like objects fall back to their ``files`` collection.
    """
    counter = getattr(idx, "file_count", None)
    if counter is not None:
        try:
            return int(counter() if callable(counter) else counter)
        except Exception:
            pass
    try:
        return len(idx.files)
    except Exception:
        if fallback is None:
            raise
        return int(fallback)


def _index_chunk_count(idx, fallback=None) -> int:
    """Cheap chunk count that never forces lazy full-chunk hydration.

    A real ``Index`` answers from ``chunk_count`` (a cached SQLite
    ``COUNT(*)`` when lazy), so status/index_meta never touch ``chunks``.
    Index-like test doubles keep the old ``len(chunks)`` behaviour; if that
    raises (a hydration tripwire), the caller's cheap fallback is used.
    """
    counter = getattr(idx, "chunk_count", None)
    if counter is not None:
        try:
            return int(counter() if callable(counter) else counter)
        except Exception:
            pass
    try:
        return len(idx.chunks)
    except Exception:
        if fallback is None:
            raise
        return int(fallback)


def load_recent() -> list[str]:
    """The most-recently-opened project paths, newest first. Cached by
    `(mtime_ns, size)` so the once-a-second `/api/state` poll never re-reads
    the file; `remember_recent` refreshes the cache when it writes."""
    global _recent_cache
    try:
        st = RECENT_FILE.stat()
        stamp = (st.st_mtime_ns, st.st_size)
    except OSError:
        return []
    with _recent_lock:
        hit = _recent_cache
        if hit is not None and hit[0] == stamp:
            return list(hit[1])
    try:
        data = json.loads(RECENT_FILE.read_text(encoding="utf-8",
                                                errors="replace"))
        result = [str(p) for p in data][:MAX_RECENT]
    except (OSError, ValueError):
        return []
    with _recent_lock:
        _recent_cache = (stamp, result)
    return list(result)


def remember_recent(root: str) -> None:
    global _recent_cache
    recent = [root] + [r for r in load_recent() if r != root]
    recent = recent[:MAX_RECENT]
    try:
        with _isolation.owner_config_change():
            if isinstance(RECENT_FILE, (str, os.PathLike)):
                recent_path = Path(RECENT_FILE)
                recent_path.parent.mkdir(parents=True, exist_ok=True)
                fileio.write_bytes(
                    recent_path, json.dumps(recent).encode("utf-8"))
            else:
                RECENT_FILE.parent.mkdir(parents=True, exist_ok=True)
                RECENT_FILE.write_text(json.dumps(recent), encoding="utf-8")
        st = RECENT_FILE.stat()
        with _recent_lock:
            _recent_cache = ((st.st_mtime_ns, st.st_size), recent)
        _drop_status_extras()
    except OSError:
        pass  # a lost recents list is not worth failing a request over


# Short-lived memo for the status poll's disk-backed extras (recent projects
# and model-card calibration). Keys carry (root, active profile, model), so a
# project or profile switch misses at once; the TTL bounds staleness otherwise.
STATUS_EXTRAS_TTL = 5.0
_status_extras: dict = {}
_status_extras_lock = threading.Lock()

_theme_cache: dict[tuple, str] = {}
_theme_cache_lock = threading.Lock()
_persona_packs_cache: dict[tuple, tuple[list[dict], str]] = {}
_persona_labels_cache: dict[tuple, dict[str, str]] = {}
_persona_cache_lock = threading.Lock()


def _path_stat_stamp(path: Path | None) -> tuple[int, int] | None:
    if path is None:
        return None
    try:
        st = path.stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _dir_entries_stamp(directory: Path | None, exts: tuple[str, ...]) -> tuple:
    if directory is None:
        return (None, ())
    try:
        dst = directory.stat()
        dir_stamp = (dst.st_mtime_ns, dst.st_size)
        files: list[tuple[str, int, int]] = []
        with os.scandir(directory) as it:
            for entry in it:
                if not entry.name.lower().endswith(exts):
                    continue
                try:
                    if entry.is_dir(follow_symlinks=False):
                        continue
                    fst = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                files.append((entry.name, fst.st_mtime_ns, fst.st_size))
        files.sort()
        return (dir_stamp, tuple(files))
    except OSError:
        return (None, ())


def _themes_cache_key(root) -> tuple:
    tpath = themes_mod.themes_path()
    proj_cfg = (Path(str(root)).expanduser() / ".pedacito" / "config.json"
                if root is not None else None)
    user_pkgs = Path(config_mod.user_config_dir()).expanduser() / "packages"
    proj_pkgs = (Path(str(root)).expanduser() / ".pedacito" / "packages"
                 if root is not None else None)
    return (
        str(root) if root is not None else "",
        str(tpath),
        _path_stat_stamp(tpath),
        _path_stat_stamp(proj_cfg),
        _path_stat_stamp(user_pkgs),
        _path_stat_stamp(proj_pkgs),
    )


def _cached_active_theme_name(root) -> str:
    key = _themes_cache_key(root)
    with _theme_cache_lock:
        hit = _theme_cache.get(key)
        if hit is not None:
            return hit
    active = str(themes_mod.get_active_theme_name(root) or "").strip().lower()
    with _theme_cache_lock:
        if len(_theme_cache) > 64:
            _theme_cache.clear()
        _theme_cache[key] = active
    return active


def _cached_persona_packs(lang: str) -> tuple[list[dict], str]:
    from .. import personas as personas_mod
    udir = personas_mod.user_personas_dir()
    stamp = _dir_entries_stamp(udir, (".json", ".toml"))
    key = (str(udir), stamp, lang)
    with _persona_cache_lock:
        hit = _persona_packs_cache.get(key)
        if hit is not None:
            return [dict(p) for p in hit[0]], hit[1]
    packs = personas_mod.list_persona_packs(lang=lang)
    digest = hashlib.sha256(
        json.dumps(packs, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()[:16]
    with _persona_cache_lock:
        if len(_persona_packs_cache) > 32:
            _persona_packs_cache.clear()
        _persona_packs_cache[key] = (packs, digest)
    return [dict(p) for p in packs], digest


def _cached_persona_labels(cfg, pack_id: str, lang: str) -> dict[str, str]:
    if cfg is None:
        return {}
    from .. import personas as personas_mod
    udir = personas_mod.user_personas_dir()
    stamp = _dir_entries_stamp(udir, (".json", ".toml"))
    picard = bool(getattr(cfg, "picard_mode", False))
    key = (str(udir), stamp, pack_id, picard, lang)
    with _persona_cache_lock:
        hit = _persona_labels_cache.get(key)
        if hit is not None:
            return dict(hit)
    labels = personas_mod.persona_labels_map(cfg, lang=lang)
    with _persona_cache_lock:
        if len(_persona_labels_cache) > 64:
            _persona_labels_cache.clear()
        _persona_labels_cache[key] = dict(labels)
    return dict(labels)


def _drop_status_extras() -> None:
    with _status_extras_lock:
        _status_extras.clear()


def _cached_status_extra(key: tuple, build):
    now = time.monotonic()
    with _status_extras_lock:
        hit = _status_extras.get(key)
        if hit is not None and now - hit[0] < STATUS_EXTRAS_TTL:
            return hit[1]
    value = build()
    with _status_extras_lock:
        if len(_status_extras) > 32:
            _status_extras.clear()
        _status_extras[key] = (time.monotonic(), value)
    return value


class Job:
    """The one running background job."""

    def __init__(self, jid: int, kind: str, title: str):
        self.id = jid
        self.kind = kind
        self.title = title
        # WP-91101: infrastructure boot jobs (project/index/check/open) are
        # never chat runs. The marker is also emitted on SSE job events and
        # /api/state job payloads.
        self.internal_boot = is_internal_boot_kind(kind)
        self.started = time.time()
        self.thread: threading.Thread | None = None
        self.active = True
        self.cancelled = False
        self.cancelled_at = 0.0
        self.client = None          # set by jobs.session, for Stop
        # Instant stream cancellation: Stop sets this token, and the LLM
        # client checks it on every SSE line (and closes the live socket).
        self.cancel_event = threading.Event()
        self.done_event = threading.Event()
        self.stop_reason = ""
        # Live streaming buffer for the Activity drawer. `llm_stream` events
        # append deltas here; /api/state carries the snapshot on every poll.
        self.live_reasoning = ""
        self.live_content = ""
        self.live_tokens = 0
        self.live_tok_per_sec = 0.0
        self.stream_phase = ""
        # Live structured progress for long non-token jobs (calibration):
        # {phase, step, total, message, percent, profile, done}.
        self.progress: dict = {}
        self.live_updated = 0.0
        self.reasoning_text = ""
        self.reasoning_started = 0.0
        self.reasoning_elapsed_ms = 0
        self.tool_timeline: list[dict] = []
        self.subagents: list[dict] = []
        self.stall_reset_at = 0.0
        # WP-9704: effective target profile/model for per-run event markers
        # (index/check/calibrate resolve these inside the job rather than
        # inheriting a stale chat model) + matched start/finish counters.
        self.target_model = ""
        self.target_profile = ""
        self.target_provider = ""
        self._run_starts = 0
        self._run_finishes = 0
        self.last_task_ok: bool | None = None
        self.last_task_stop_reason = ""
        self.last_task_error = ""
        # Canonical terminal outcome of this job, set once the worker settles:
        # "success" | "failed" | "cancelled" | "partial" | "blocked" ("" while
        # still running). History, notifications and queue draining read this
        # single field so a nonzero Auto exit is never mistaken for success.
        self.terminal_status = ""
        # A completed `new` job reports the project it created, so the page
        # can adopt the workspace without a manual refresh (see end_job).
        self.project_root = ""
        # The run's aggregated LLM telemetry (events.end_run), filled when
        # the worker finishes: tokens, elapsed, speed, model, provider.
        self.telemetry: dict = {}
        # WP-9902 live running token/USD telemetry (own + inclusive subagent
        # spend + strict-cap headroom), streamed mid-run.
        self.live_telemetry: dict = {}
        self._live_telemetry: dict = {}
        self._live_turn: dict = {
            "tokens_in": 0, "tokens_out": 0, "cost_usd": 0.0}
        self._live_own_usage: dict = {
            "input": 0, "cached": 0, "output": 0, "reasoning": 0,
            "total": 0, "cost_usd": 0.0}
        self._live_subagent_usage: dict = {
            "tokens_in": 0, "tokens_out": 0, "cost_usd": 0.0}
        # Per-run trace key (H3): every turn gets its own event-log session key
        # so the Execution Trace Inspector shows one run per turn.
        self.run_id = ""
        # Workspace lock ownership (WP-9103 3A-B1): the explicit `LockOwner`
        # token this job acquired, and the root it was acquired on. Pop-and-
        # release is atomic (under State.lock) so the HTTP thread's Force Stop
        # and this worker's `session()` teardown can never double-release, and
        # a late worker can never release a newer job's distinct token.
        self.lock_owner = None
        self.lock_root = None


class Review(review_mod.StagedReview):
    """A set of proposed file changes waiting for the user's decision.

    `done` is set when a job thread is blocked on the answer (the loop's
    review step); a deferred review has no waiter and applies directly."""

    def __init__(self, rid: int, task: str, diffs: list, writer,
                 on_discard=None, partial_ok: bool = True, clause_texts=None,
                 *, session_id="", review_id="", thread_id="", root=None,
                 loop_checkpoint=False):
        super().__init__(
            review_id=review_id or "rev_" + uuid.uuid4().hex,
            session_id=session_id, task=task, diffs=diffs, writer=writer,
            on_discard=on_discard, partial_ok=partial_ok,
            clause_texts=dict(clause_texts or {}), created_at=time.time())
        self.id = rid
        self.created = self.created_at
        self.thread_id = thread_id
        self.root = root
        self.loop_checkpoint = loop_checkpoint
        self.preimages: dict[str, list] = {}
        self.root_task_id = ""


class _GuiReviewQueue(review_mod.ReviewQueue):
    """The queue id and legacy int id must address the very same proposal.

    Run selection once, under the state's apply lock, rather than first
    editing a queue copy and then passing indices to a different writer.
    """

    def __init__(self, state):
        super().__init__(state.session_id)
        self.state = state

    def bind(self, rv: Review) -> None:
        with self._lock:
            self._reviews[rv.review_id] = rv

    def stage(self, *, ttl_s=None, **kwargs):
        if self.state.root is None:
            return super().stage(ttl_s=ttl_s, **kwargs)
        rv = self.state.stage_review(kwargs)
        rv.expires_at = rv.created_at + (
            self.default_ttl_s if ttl_s is None else max(0.0, float(ttl_s)))
        if callable(self.listener):
            self.listener(rv)
        return rv

    def decide(self, review_id, action, *, files=None, accepted_hunks=None):
        rv = self.get(review_id)
        if not isinstance(rv, Review):
            return super().decide(review_id, action, files=files,
                                  accepted_hunks=accepted_hunks)
        if self.state.review is not rv:
            return False, "This review is no longer active."
        if rv.expires_at and time.time() >= rv.expires_at:
            self.state.decide_review(rv.id, "reject", None)
            return False, "This review expired; stage it again."
        return self.state.decide_review(rv.id, action, files, accepted_hunks)


def _review_path(ref: str) -> Path:
    # The project thread is untrusted. Only an opaque id can point into
    # private user state; proposals (including hand edits) are never in chat.
    if not re.fullmatch(r"rev_[0-9a-f]{32}", ref):
        raise ValueError("invalid pending review reference")
    return config_mod.USER_STATE_DIR / "gui" / "reviews" / (ref + ".json")


def _review_image(root: Path, rel: str) -> tuple[Path, bytes | None]:
    p = Path(rel).expanduser()
    path = p.resolve() if p.is_absolute() else security.resolve_safe_path(root, rel)
    if security.is_sensitive_path(path):
        raise ValueError("sensitive review target")
    try:
        return path, path.read_bytes()
    except FileNotFoundError:
        return path, None


def _image_pin(path: Path, raw: bytes | None) -> list:
    # FileDiff.sha hashes normalized text, conflating absent and empty
    # files. Pin exact bytes and resolved target as well (including BOM/EOL).
    return [str(path), hashlib.sha256(raw).hexdigest() if raw is not None else None]


def _pin_review(rv: Review) -> None:
    rv.preimages.clear()
    if rv.root is None or rv.on_discard is not None:
        return
    for fd in rv.diffs:
        for rel in (fd.rel, *fd.renames_from):
            try:
                rv.preimages[rel] = _image_pin(*_review_image(rv.root, rel))
            except (security.SecurityError, OSError, ValueError):
                # An unreadable baseline must fail closed until explicit reload.
                continue


def _checked_review_images(rv: Review) -> dict:
    """Validate the entire selected batch before any writer or permission."""
    images = {}
    if rv.root is None or rv.on_discard is not None:
        return images
    for fd in rv.diffs:
        for rel in (fd.rel, *fd.renames_from):
            path, raw = _review_image(rv.root, rel)
            stale = rv.preimages.get(rel) != _image_pin(path, raw)
            if rel == fd.rel:
                text = fileio.read_text(path) if raw is not None else ""
                sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
                stale |= sha != (fd.sha or hashlib.sha256(b"").hexdigest())
            if stale:
                raise ValueError(f"{rel} changed on disk")
            if path.is_relative_to(rv.root):
                images[rel] = (path, raw)
    return images


def _record_review_effects(rv: Review, images: dict) -> None:
    """Own only selected paths that the successful writer actually changed."""
    effects = []
    for rel, (path, before) in images.items():
        target, after = _review_image(rv.root, rel)
        if path != target:
            raise ValueError(f"{rel} changed target during acceptance")
        if before == after:
            continue
        effects.append({
            "path": path.relative_to(rv.root).as_posix(),
            "before": before, "after": after,
            "sequence": len(effects) + 1,
            "metadata": {"review_id": rv.review_id, "session_id": rv.session_id,
                         "thread_id": rv.thread_id, "edited": rel in rv.edits,
                         "accepted_hunks": rv.accepted_hunks.get(rel)},
        })
    ctx = checkpoints._peek_active_effect_run(rv.root) or {}
    identity = dict(acceptance_type="review", acceptance_id=rv.review_id,
                    root_task_id=rv.root_task_id,
                    task_id=ctx.get("task_id") or rv.review_id,
                    run_id=ctx.get("run_id") or rv.review_id)
    if rv.loop_checkpoint:
        # execute_step._review records the post-run checkpoint on wake.
        # WP00 binds these pre-recorded effects to it by active run id.
        checkpoints.record_accepted_effects(rv.root, effects, **identity)
    else:
        # A deferred/reopened review has no waiting loop to checkpoint it.
        checkpoints.create_checkpoint(rv.root, "review: GUI sign-off",
                                      accepted_effects=effects, **identity)


def before_text(fd) -> str:
    """The file's text before the change: the recorded original when the
    diff carries one, else rebuilt from the diff rows."""
    stored = getattr(fd, "before_text", "")
    if stored:
        return stored
    return "\n".join(r.a for r in fd.rows if r.kind not in ("insert", "skip"))


def pack_rows(rows) -> list:
    """Compact JSON form of diff rows for the browser.

    Displayed line text passes through `safety.redact`, so an accidental
    embedded token (`sk-...`, `ghp_...`, `AKIA...`) never reaches the JSON
    preview payload. The FileDiff's before/after text is left intact for the
    real write."""
    out = []
    for r in rows:
        if r.kind == "skip":
            out.append(["skip", r.hidden, r.fold])
        else:
            a = safety.redact(r.a)
            b = safety.redact(r.b)
            a_spans = [list(s) for s in r.a_spans] if a == r.a else []
            b_spans = [list(s) for s in r.b_spans] if b == r.b else []
            out.append([r.kind, r.a_no, a, r.b_no, b,
                        a_spans, b_spans, r.fold,
                        getattr(r, "hunk", -1)])
    return out


def pack_hunks(hunks) -> list:
    """Compact JSON form of a file's hunks for the browser's per-hunk
    checkboxes (empty for legacy diffs and display-only rename sources)."""
    return [{"index": h.index, "a_start": h.a_start, "a_count": h.a_count,
             "b_start": h.b_start, "b_count": h.b_count,
             "added": h.added, "removed": h.removed, "rows": list(h.rows),
             "clauses": list(getattr(h, "clauses", ()))}
            for h in (hunks or [])]


def staged_review_meta(staged) -> dict:
    """JSON-safe summary for a per-session `review.StagedReview`."""
    return {
        "id": staged.review_id,
        "review_id": staged.review_id,
        "session_id": staged.session_id,
        "task": safety.redact(staged.task),
        "outcome": staged.outcome,
        "detail": staged.detail,
        "partial_ok": staged.partial_ok,
        "pending": not staged.outcome,
        "clause_texts": {k: safety.redact(v)
                         for k, v in (staged.clause_texts or {}).items()},
        "unaccepted": list(staged.unaccepted),
        "accepted_hunks": dict(staged.accepted_hunks or {}),
        "files": [{
            "rel": d.rel,
            "added": d.added,
            "removed": d.removed,
            "message": safety.redact(d.message),
            "source": d.removed_source,
            "renames_from": list(d.renames_from),
            "edited": d.rel in staged.edits,
            "clauses": list(getattr(d, "clauses", ())),
            "hunks": pack_hunks(getattr(d, "hunks", ())),
            "accepted_hunks": (
                list(d.hunk_selection)
                if getattr(d, "hunk_selection", None) is not None else None),
        } for d in staged.diffs],
    }


def staged_review_file(staged, rel: str) -> dict | None:
    """One staged review's rows for `/api/review/file`."""
    for fd in staged.diffs:
        if fd.rel == rel:
            return {
                "rel": fd.rel,
                "rows": pack_rows(fd.rows),
                "after": staged.edits.get(rel, fd.after_text),
                "added": fd.added,
                "removed": fd.removed,
                "message": safety.redact(fd.message),
                "hunks": pack_hunks(getattr(fd, "hunks", ())),
            }
    return None


def staged_review_rediff(staged, rel: str, text: str) -> dict | None:
    """Hand-edit one staged file and return its diff against the original."""
    if staged.outcome or not staged.partial_ok:
        return None
    fd = next((d for d in staged.diffs if d.rel == rel), None)
    if fd is None or fd.removed_source:
        return None
    before = before_text(fd)
    text = str(text or "").replace("\r\n", "\n")
    rows, added, removed, hunks = review_mod.build_diff(before, text)
    fd.rows, fd.added, fd.removed = rows, added, removed
    fd.after_text = text
    fd.hunks = hunks
    fd.hunk_selection = None
    staged.edits[rel] = text
    return {"rel": rel, "rows": pack_rows(rows), "after": text,
            "added": added, "removed": removed,
            "message": safety.redact(fd.message),
            "hunks": pack_hunks(hunks)}


def _disk_text_and_sha(root: Path | None, rel: str) -> tuple[str, str, bool]:
    """Read `rel` (in-root or external) from disk using the same LF-normalized
    SHA-256 helper as `review.write_files`. Returns `(text, sha, ok)`."""
    raw = str(rel or "").strip()
    if not raw:
        return "", "", False
    try:
        p = Path(raw).expanduser()
        if not p.is_absolute():
            if root is None:
                return "", "", False
            target = security.resolve_safe_path(Path(root), raw)
        else:
            if root is not None:
                try:
                    p.resolve().relative_to(Path(root).resolve())
                    target = security.resolve_safe_path(Path(root), raw)
                except ValueError:
                    target = p.resolve()
            else:
                target = p.resolve()
    except (security.SecurityError, OSError, ValueError):
        return "", "", False
    if security.is_sensitive_path(target):
        return "", "", False
    try:
        text, _ = fileio.read(target, errors="replace")
    except FileNotFoundError:
        return "", hashlib.sha256(b"").hexdigest(), True
    except OSError:
        return "", "", False
    return text, hashlib.sha256(text.encode("utf-8")).hexdigest(), True


def _reload_diffs_from_disk(diffs: list, edits: dict[str, str],
                            root: Path | None) -> list[str]:
    """Recompute each FileDiff's `before_text`, `sha`, `rows`, and `hunks`
    against the current disk state so external-edit conflicts can be resolved
    without throwing away the staged review."""
    reloaded: list[str] = []
    for fd in diffs:
        disk_text, disk_sha, ok = _disk_text_and_sha(root, fd.rel)
        if not ok:
            continue
        if disk_sha != getattr(fd, "sha", ""):
            reloaded.append(fd.rel)
        after = edits.get(fd.rel, fd.after_text)
        rows, added, removed, hunks = review_mod.build_diff(disk_text, after)
        fd.before_text = disk_text
        fd.sha = disk_sha
        fd.rows = rows
        fd.added = added
        fd.removed = removed
        fd.hunks = [] if fd.removed_source else hunks
        fd.hunk_selection = None
    return reloaded


def staged_review_reload(staged, root: Path | None) -> dict | None:
    """Re-diff a queued `StagedReview` against current disk state."""
    if staged is None or staged.outcome:
        return None
    reloaded = _reload_diffs_from_disk(staged.diffs, staged.edits, root)
    staged.accepted_hunks = {}
    return {"review": staged_review_meta(staged), "reloaded_files": reloaded}


def profile_catalog(cfg, calibration: dict | None = None) -> list[dict]:
    """Every configured profile with the badges the topbar and profile lists
    need, sorted by name. `profiles` in `/api/state` stays a list of names for
    older clients; this is the richer companion keyed by the same names.

    `tier` prefers the explicit profile key, then the active profile's resolved
    tier, then the same name heuristic `config.load` uses. `specialties` is the
    explicit list, or what the model card detected when the config left it
    empty."""
    from .. import imagegen as imagegen_mod
    from .. import providers as providers_mod

    calibration = calibration or {}
    try:
        from .. import modelcard as modelcard_mod
        raw_cards = modelcard_mod._load_all()
    except Exception:
        raw_cards = {}
    out: list[dict] = []
    for name in sorted((cfg.profiles or {}) if cfg is not None else {}):
        body = (cfg.profiles or {}).get(name) or {}
        body = body if isinstance(body, dict) else {}
        cal = calibration.get(name) or {}
        tier = str(body.get("tier") or "")
        if not tier and cfg is not None and name == cfg.active_profile:
            tier = str(getattr(cfg, "active_tier", "") or "")
        if not tier:
            try:
                tier = str(config_mod._guess_tier(name, body) or "")
            except (AttributeError, TypeError, ValueError, RuntimeError) as exc:
                logger.debug("Could not guess model tier for %s: %s", name, exc)
                tier = ""
        specialties = body.get("specialties") or ()
        if not specialties:
            choices = cal.get("card_choices") or {}
            specialties = choices.get("specialties") or ()
        model_id = str(body.get("model")
                       or (cfg.model if cfg is not None else "") or "")
        body_base = str(body.get("base_url") or "")
        body_provider = str(body.get("provider") or body.get("server_type") or "")
        cfg_base = str((cfg.base_url if cfg is not None else "") or "")
        cfg_provider = str((getattr(cfg, "provider", "")
                            if cfg is not None else "") or "")
        # H5-23: when a profile names a hosted provider without overriding
        # base_url, do NOT inherit a local active profile's base_url.
        if body_base:
            base_url = body_base
            # Phase-A: the profile's OWN endpoint decides locality. Never
            # inherit the active config's provider label, which would
            # misclassify a hosted base_url (api.deepseek.com) as local when
            # cfg.provider is a local runtime like "lemonade".
            provider = body_provider
            is_hosted = not config_mod._endpoint_is_local(base_url, provider)
        elif body_provider:
            if not providers_mod.is_local_runtime_label(body_provider):
                base_url = ""
                provider = body_provider
                is_hosted = True
            else:
                base_url = cfg_base
                provider = body_provider
                is_hosted = not config_mod._endpoint_is_local(base_url, provider)
        else:
            base_url = cfg_base
            provider = cfg_provider
            if base_url or provider:
                is_hosted = not config_mod._endpoint_is_local(base_url, provider)
            else:
                is_hosted = bool(cal.get("is_hosted"))

        # Cached authoritative metadata (from scan/import/calibration cards)
        # is a fallback when the profile body and calibration view carry no
        # labels/recipe (the loader keeps only known profile settings).
        card = raw_cards.get(f"{base_url.rstrip('/')}|{model_id}") \
            if isinstance(raw_cards, dict) and model_id else None
        card = card if isinstance(card, dict) else {}
        modality = str(
            body.get("modality")
            or (getattr(cfg, "modality", "")
                if cfg is not None and name == cfg.active_profile else "")
            or ""
        ).strip().lower()
        recipe_raw = (body.get("recipe") or cal.get("recipe")
                      or card.get("recipe") or "")
        recipe = str(recipe_raw).strip().lower()
        labels_raw = (body.get("labels") or cal.get("labels")
                      or card.get("labels"))
        if isinstance(labels_raw, str):
            labels_list = [p.strip() for p in labels_raw.split(",")
                           if p.strip()]
        elif isinstance(labels_raw, (list, tuple, set, frozenset)):
            labels_list = [str(p).strip() for p in labels_raw
                           if str(p or "").strip()]
        else:
            labels_list = []
        labels = labels_list or None
        meta_mod = imagegen_mod.metadata_modality(
            labels=labels, recipe=recipe or None)
        # Reconcile a legacy contradictory modality="image" badge only when
        # authoritative server metadata proves the model is a text/vision chat
        # model. With no contradicting metadata the explicit setting stands.
        effective_modality = modality
        if modality == "image" and meta_mod == "text":
            effective_modality = "text"
        is_img = bool(
            effective_modality == "image"
            or imagegen_mod.is_image_model(
                model_id,
                labels=labels,
                recipe=recipe or None,
                modality=effective_modality or None,
            )
            or (cal.get("is_image_model")
                and effective_modality not in ("text", "audio", "embedding")
                and meta_mod != "text")
        )
        raw_so = body.get("sort_order")
        sort_order = (
            raw_so
            if isinstance(raw_so, int) and not isinstance(raw_so, bool) and raw_so >= 0
            else None
        )
        from . import settings_api as _sapi
        entry = {
            "name": name,
            "model": model_id,
            "base_url": base_url,
            "provider": provider,
            "provider_key": _sapi.profile_provider_key(body, base_url),
            "tier": tier,
            "sort_order": sort_order,
            "specialties": [str(t) for t in specialties],
            "is_hosted": bool(is_hosted),
            "is_image_model": is_img,
            "modality": "image" if is_img else "text",
            "calibrated": bool(cal.get("calibrated")),
            "calibrated_at": str(cal.get("calibrated_at") or ""),
            "calibrated_age_days": int(cal.get("calibrated_age_days") or 0),
            "calibrated_stale": bool(cal.get("calibrated_stale")),
            "card_score": float(cal.get("card_score") or 0.0),
            "active": bool(cfg is not None and name == cfg.active_profile),
            # Resolved auto-tuning numbers for the active profile (the only
            # profile config.load has actually tuned); data for the model
            # card, never new chrome.
            "auto_tune": bool(getattr(cfg, "auto_tune", False))
            if cfg is not None and name == cfg.active_profile else False,
            "context_tokens": (int(getattr(cfg, "context_tokens", 0) or 0)
                               if cfg is not None
                               and name == cfg.active_profile else 0),
            "context_origin": (
                str((getattr(cfg, "sources", None) or {}).get(
                    "context_tokens", "default"))
                if cfg is not None and name == cfg.active_profile else ""),
            "timeout": (float(getattr(cfg, "timeout", 0) or 0)
                        if cfg is not None
                        and name == cfg.active_profile else 0.0),
            "max_concurrency": (
                int(getattr(cfg, "max_concurrency", 0) or 0)
                if cfg is not None and name == cfg.active_profile else 0),
        }
        # Authoritative server labels/recipe are forwarded to the GUI vision
        # gate; a `"vision"` label marks a vision-capable chat model even when
        # its name lacks a vendor vision marker (e.g. qwen3_5-4b-3d-coder).
        if labels_list:
            entry["labels"] = labels_list
        if recipe:
            entry["recipe"] = recipe
        vision_flag = cal.get("vision") if isinstance(
            cal.get("vision"), bool) else None
        if vision_flag is None and isinstance(body.get("vision"), bool):
            vision_flag = bool(body.get("vision"))
        if vision_flag is None and isinstance(card.get("vision"), bool):
            vision_flag = bool(card.get("vision"))
        if labels_list:
            vision_flag = bool(imagegen_mod.labels_support_vision(labels_list))
        if isinstance(vision_flag, bool):
            entry["vision"] = vision_flag
        out.append(entry)
    return out


DEFAULT_SESSION_ID = "gui-default"
# WP-91103A: the user's manual GUI tab order persists in the per-user state
# dir (a UI preference, never project state) so a reload -- or a second window
# -- reopens the same tab sequence.
TAB_ORDER_FILE = "gui_tab_order.json"


def tab_order_path() -> Path:
    """Absolute path of the persisted GUI tab-order file."""
    try:
        return Path(config_mod.USER_STATE_DIR) / "gui" / TAB_ORDER_FILE
    except Exception:
        return Path.home() / ".local" / "state" / "pedacito" / "gui" / TAB_ORDER_FILE


def load_tab_order() -> list[str]:
    """The persisted tab order (possibly empty; never raises)."""
    try:
        with open(tab_order_path(), "r", encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError):
        return []
    order = raw.get("order") if isinstance(raw, dict) else raw
    if not isinstance(order, list):
        return []
    out: list[str] = []
    for item in order:
        sid = str(item or "").strip()
        if sid and sid not in out:
            out.append(sid)
    return out


def save_tab_order(order: Any) -> None:
    """Persist the tab order; every failure degrades to memory-only silence."""
    ids = [str(s or "").strip() for s in (order or [])]
    ids = [s for i, s in enumerate(ids) if s and s not in ids[:i]]
    path = tab_order_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fileio.write(path, json.dumps({"order": ids}))
    except Exception:
        logger.debug("Could not persist the GUI tab order", exc_info=True)


def resolve_post_session(body=None):
    """Resolve the GUI session a POST route addresses (H1).

    The HTTP layer already binds any `?session_id=` / `X-Pedacito-Session` to
    the ambient session context; this fills the remaining gap: a JSON body's
    ``session_id``. The header/query wins when both are present.

    Returns ``(sid, error)``: ``sid`` is the effective session id ("" = the
    default tab), and ``error`` is None, or an ``(http_status, payload)`` the
    route must return verbatim when the body names an unknown session -- never
    silently falling back to the default tab.
    """
    sess = session_ctx.current_session()
    header_sid = str(getattr(sess, "session_id", "") or "").strip()
    if header_sid:
        return header_sid, None
    body_sid = ""
    if isinstance(body, dict):
        body_sid = str(body.get("session_id") or "").strip()
    if not body_sid:
        return "", None
    if REGISTRY.get(body_sid, create=False) is None:
        return "", (404, {"ok": False, "detail": f"unknown session {body_sid!r}"})
    return body_sid, None


def use_session_scope(sid: str):
    """A context manager binding ``sid`` as the active GUI session (no-op for
    the default tab / an empty sid)."""
    if not sid:
        return contextlib.nullcontext()
    return session_ctx.use_session(session_ctx.SessionContext(session_id=sid))


def _external_read_covered(run_allow, session_allow, key: str) -> bool:
    """True when `key` (a resolved external directory path) is already covered
    by an `allow_run`/`allow_session` grant for `CAT_EXTERNAL_READ`: it equals
    an already-granted directory root or sits inside one. An overly broad
    granted root only ever matches exactly, never as a prefix, and symlinks
    are resolved before the comparison."""
    if not key:
        return False
    for grp in (run_allow, session_allow):
        for cat, k in grp:
            if cat != security.CAT_EXTERNAL_READ:
                continue
            if security._external_read_grant_matches(key, k):
                return True
    return False


def _external_write_covered(run_allow, session_allow, key: str) -> bool:
    """True when `key` (a resolved external file path or folder) is covered by
    an `allow_run`/`allow_session` grant for `CAT_EXTERNAL_WRITE`. Overly broad
    or host-denylisted granted roots never prefix-match."""
    if not key:
        return False
    for grp in (run_allow, session_allow):
        for cat, k in grp:
            if cat != security.CAT_EXTERNAL_WRITE:
                continue
            if security._external_write_grant_matches(key, k):
                return True
    return False


def _workspace_write_covered(run_allow, session_allow, info: dict,
                             root: str) -> bool:
    """True when a workspace-write session sentinel covers this request."""
    sentinel = (security.CAT_MODE_ESCALATION,
                security.WORKSPACE_WRITE_SENTINEL)
    if sentinel not in session_allow and sentinel not in run_allow:
        return False
    return security.workspace_write_scope_allowed(
        raw_key=str(info.get("key") or ""),
        setting_key=str(info.get("setting_key") or ""),
        detail=str(info.get("detail") or ""),
        target_path=str(info.get("target_path") or ""),
        project_root=str(root or ""),
    )


def _shell_request_covered(run_allow, session_allow, category: str,
                           cmd: str, root: str) -> bool:
    """True when a shell/test request is covered by a safe command family
    grant or the sandboxed workspace-shell session sentinel."""
    if category not in (security.CAT_SHELL, security.CAT_TEST_EXECUTION):
        return False
    if not cmd:
        return False
    families = (security.CAT_SHELL, security.CAT_TEST_EXECUTION)
    fam = security.shell_command_family(cmd)
    if fam:
        fkey = (category, security.SHELL_FAMILY_PREFIX + fam)
        alt_key = (security.CAT_SHELL if category == security.CAT_TEST_EXECUTION
                   else security.CAT_TEST_EXECUTION,
                   security.SHELL_FAMILY_PREFIX + fam)
        for grp in (run_allow, session_allow):
            if fkey in grp or alt_key in grp:
                return True
    if any((cat, security.SANDBOX_WORKSPACE_SHELL_SENTINEL)
           in session_allow for cat in families):
        if security.sandbox_workspace_shell_allowed(cmd, root=root or None):
            return True
    return False


def _taint_quarantined(capability: str, detail: str = "") -> bool:
    """True when the active session turn is taint-quarantined for `capability`."""
    try:
        from .. import taint
        quarantined, _reason = taint.quarantine_gate(capability, detail or "")
        return bool(quarantined)
    except Exception:
        return False


def _is_external_write_blocked(key: str, target_path: str = "",
                               flagged: bool = False) -> bool:
    """True when an external write target or folder must not be cached or
    persisted as an Always-Allow / session-folder grant."""
    if flagged:
        return True
    for candidate in (key, target_path):
        text = str(candidate or "").strip()
        if not text:
            continue
        try:
            if security.is_external_always_allow_blocked(Path(text))[0]:
                return True
        except (OSError, ValueError):
            return True
    return False


def _external_write_always_allow_refusal(req: dict) -> str:
    """The reason an "Always Allow" on a `CAT_EXTERNAL_WRITE` request cannot be
    persisted, or "" when it can (C5-M8).

    Reuses `security.external_write_always_allow_refusal` against the exact
    target path and the grant key, so the GUI reports the same refusal that
    `save_trusted_external_write_root` enforces -- and the user sees explicit
    feedback instead of a silent no-op."""
    if str(req.get("category") or "") != security.CAT_EXTERNAL_WRITE:
        return ""
    project_root = str(req.get("project_root") or "")
    for candidate in (req.get("target_path"), req.get("key")):
        text = str(candidate or "").strip()
        if not text:
            continue
        try:
            p = Path(text)
        except (TypeError, ValueError):
            continue
        if not p.is_absolute():
            continue
        reason = security.external_write_always_allow_refusal(project_root, p)
        if reason:
            return reason
    if not security.normalize_project_root(project_root):
        return "no project root"
    return ""


class State:
    """Everything held between HTTP requests (one active session/project)."""

    def __init__(
        self,
        session_id: str = DEFAULT_SESSION_ID,
        *,
        load_global_threads: bool = True,
    ):
        self.session_id = str(session_id or DEFAULT_SESSION_ID)
        self.lock = threading.RLock()
        self.bus = Bus()
        self.root: Path | None = None
        self.args: SimpleNamespace | None = None
        self.cfg = None
        # Theme fallback for a project-less session: the user config, cached
        # by (mtime, size) so a polling /api/state does not re-read the file.
        self._user_cfg = None
        self._user_cfg_stamp = None
        self._user_raw_prefs = None
        # The full global config for a project-less session (profiles, model,
        # toggles). Separate from `_user_cfg` because that one is cosmetic and
        # may be a partial load; this is what /api/state reports and what a
        # standalone Ask runs on. Cached by (mtime, size, selected profile).
        self._global_cfg = None
        self._global_cfg_stamp = None
        self.client = None
        self._idx = None
        self._agent = None
        self._lazy_index_pending = False
        self._lazy_index_event: threading.Event | None = None
        self._lazy_index_lock = threading.Lock()
        self.profile_request = ""
        # WP-9802: per-profile, session-only skill gate overrides:
        # {profile_name: {skill_name: True}}. Never persisted to config.toml.
        self.skill_overrides_by_profile: dict[str, dict[str, bool]] = {}
        self.index_gen = 0
        self._monorepo_cache: tuple[str, str, dict[str, Any]] | None = None
        # auto-detected `.pedacito/index.db` metadata (see `set_root`):
        # {"indexed": bool, "files": n, "chunks": n, "time": mtime}
        self.index_meta: dict = detect_index_meta(self.root)
        # Optional debounced incremental AST watcher (see gui.jobs.open_project)
        # when `cfg.index_watch` is enabled; None when off or no project is open.
        self.index_watcher = None

        self.job: Job | None = None
        self._job_counter = 0
        # WP-91101: calm project-open progress/liveness surface for
        # /api/state. Always present; `active` is True from the moment
        # open_project starts until critical readiness + background index/
        # security work reach phase "ready". `heartbeat` is wall-clock time
        # touched every ~0.5s by the background worker and on phase changes.
        self.project_open: dict[str, Any] = {
            "active": False,
            "phase": "",
            "label": "",
            "started": 0.0,
            "heartbeat": 0.0,
            "internal_boot": True,
        }
        self._project_open_token = 0
        self.error = ""
        self.note = ""
        # Last config-load failure for the adopted project root (R03): when
        # `open_project` fails validation after `set_root`, a later index
        # build surfaces this actionable ConfigError instead of dereferencing
        # an unloaded client.
        self._config_error = ""
        # Busy-session prompt queue (WP-5403): follow-up prompts parked while a
        # job runs, then auto-fired in order once it settles cleanly. Each item
        # is {"id", "text", "mode", "created_at", "pinned"}; `text` holds the
        # raw user intent in memory (redacted on every outbound copy).
        self.prompt_queue: list[dict[str, Any]] = []
        # Per-session profile/model override (WP-5403): the explicit model this
        # tab was switched to via /api/sessions/<id>/profile ("" = none).
        self.model_override: str = ""
        # Per-session thinking-level override (WP-8603b): explicit canonical
        # thinking_level chosen via topbar dropdown (None = use profile/config).
        self.thinking_override: str | None = None
        # Tab bar / sidebar state (WP-5402): the tab's display title, the
        # last finished job's outcome, and when the tab last changed.
        self.title = ""
        self.last_job_error = ""
        self.last_job_done = False
        # The last finished job's canonical terminal outcome (W089): persisted
        # after `job_payload` empties so /api/state, the tab badge and the
        # hidden-tab notification still see "failed"/"cancelled"/"success".
        self.last_job_terminal_status = ""
        # Last resolved unified-chat route (WP-8007); cleared on project open
        # and reset with the rest of State so a reused State never inherits a
        # stale ask->task escalation guard.
        self.last_resolved_route = ""
        self._last_echoed_turn_id = ""
        # WP-9208-B2: last active run's billing mode + exported receipt path.
        self.last_budget_mode = ""
        self.last_receipt_path = ""
        # WP-9619: job/refresh paths replace this cached projection.  State
        # polls only copy it; they never open or scan a billing ledger.
        self._usage_report = None
        self._usage_report_error = ""
        self._usage_report_session_id = ""
        self._usage_report_root = ""
        self._usage_report_root_task_id = ""
        # WP-9621: short-TTL owner-scoped cutover status and unconfirmed drafts.
        # Routine /api/state polls never read these or open a cutover ledger.
        self._cutover_cache: dict[tuple, tuple[float, dict]] = {}
        self._cutover_drafts: dict[tuple, dict] = {}
        # Active rate-limit countdown metadata (WP-9105 5C): the single source
        # of truth the page hydrates RateLimitCard from on reload/tab switch.
        # None while no hosted call is parked; set by `gui.jobs` when a call
        # pauses (or waits in-place) and cleared on resume/complete/cancel.
        self.rate_limit: dict | None = None
        self.updated_at = 0.0
        # Root of the last completed `new` job: /api/state carries it so a
        # page that missed the SSE job-end event still adopts the project.
        self.new_project_root = ""

        self.model_checked = False
        self.model_status = ""
        self.model_ok: bool | None = None
        # Latest profile-name -> available|unavailable|offline|unknown map,
        # computed from the /api/servers poll (never a new probe). The profile
        # switch guard reads it; the topbar picker gets it from the response.
        self.profile_availability: dict[str, str] = {}

        # Last detected project test command for the topbar's Post-edit
        # verify tooltip. /api/state polls once a second, so the walk of
        # test-file globs and runner probes is cached with stale-while-revalidate
        # and a single-flight background guard keyed by (root, test_command).
        self._detect_test: tuple[str, str, str, float] = ("", "", "", 0.0)
        self._detect_test_stale = False
        self._detect_test_inflight: dict[tuple[str, str], threading.Event] = {}

        self.messages: list[dict] = []
        self._mid = 0
        self._msg_revs: dict[int, int] = {}
        self._scrub_cache: dict[tuple[str, int], tuple[tuple, dict]] = {}
        self.term = ""

        # Per-scope chat threads (see `save_active_thread`): the open project's
        # `.pedacito/gui/threads/`, or the per-user global folder while no
        # project is open. `messages` IS the active record's list while a
        # thread is attached, so every turn that lands in the transcript lands
        # in the thread too.
        self.threads: dict[str, dict] = {}
        self.thread_id = ""
        self._thread_io = threading.Lock()
        self._thread_save_error = None
        self._mirror_lock = threading.Lock()
        self._last_thread_save = 0.0
        self._deferred_global_threads = False
        self.review: Review | None = None
        # Avoid reusing another thread's or a previous process's int id.
        self._rid = uuid.uuid4().int & ((1 << 48) - 1)
        self.apply_lock = threading.Lock()
        if load_global_threads:
            self._load_threads()
        else:
            rec = self._new_thread_locked()
            self.threads[rec["id"]] = rec
            self._attach_thread(rec)

        # Live Permission Broker: a gated tool call (web fetch,
        # pip install, unapproved shell command, sensitive file read) parks
        # its worker thread here until the browser modal answers, the
        # request matches an "Allow for Run" pattern, or it times out into a
        # clean denial. `_perm_slots` maps request id -> waiter;
        # `pending_permission` is the modal's payload (the oldest waiter).
        self.pending_permission: dict | None = None
        self._perm_slots: dict[tuple[str, str], dict] = {}
        self._perm_seq = 0
        # "Allow for Run" grants, cleared at run end and pause/resume boundaries.
        self.run_allow: set[tuple[str, str]] = set()
        # "Allow for Session" / "Always Allow" grants for this GUI session;
        # expired automatically whenever managed or project policy changes.
        self.session_allow: set[tuple[str, str]] = set()
        # Loopback ports approved for `CAT_LOCAL_SERVICE` commands this session.
        self.local_service_ports: set[int] = set()
        # Live (never persisted) allow_write flips from a workspace-write
        # session grant; restored only when session grants reset.
        self._transient_allow_write_cfgs: list[tuple[object, bool]] = []
        self._policy_fingerprint: str | None = None

        self.steer_queue: queue.Queue[str] = queue.Queue()
        # WP-9316: per-session control plane (created lazily by ensure_control)
        # that serialises idempotent control commands and answers each with a
        # stable accepted/pending_boundary/applied/rejected/superseded result.
        self.control: Any = None
        self.retry_request = None
        # Explicit-resume gate: initializing or reopening a GUI state only
        # reports metadata about an interrupted/finished run; it never
        # auto-restarts a job or replays a prompt. A user Resume click (or an
        # explicit call to jobs.resume_pending_run) is required to dispatch.
        self.resume_requires_explicit_action = True
        self.resumable_run: dict | None = None
        self._qid = 0
        self._answers: dict[int, dict] = {}
        self.question_mid = 0

        self.last_backup_dir: Path | None = None
        self.last_auto: dict = {}
        # Compact redacted turn-failure ledger for the most recent failed run
        # (E-03): exit code, blocking PlanIssues, an error summary and a
        # bounded stderr tail. Persisted on the thread so a follow-up turn in
        # the same thread sees exactly why the last run failed.
        self.last_turn_failure: dict | None = None
        # Backup-list cache for the /api/state poll: (root, backups-dir
        # mtime_ns) -> [Path]. A backup/restore/prune changes the dir's mtime
        # and therefore invalidates it.
        self._backups_cache: tuple[tuple, list] | None = None
        self.plan_path: Path | None = None
        # Structured `gate_plan()` blockers from the last Auto/plan run (U-03),
        # surfaced in the Plan tab banner and the chat result card.
        self.plan_issues: list[dict] = []
        # Most recent built-in benchmark result (see pedacito.benchmarks and
        # gui.jobs.run_benchmark). Kept in memory so the Benchmarks dialog can
        # show the scorecard and the Open Generated Project button without a
        # second model call.
        self.benchmark: dict | None = None

        # Context-aware auto-update (pedacito.update): the startup check's
        # notice (None until a check lands) and the live upgrade subprocess.
        # The banner is data-driven from these; nothing here blocks startup.
        self.update: dict | None = None
        self.update_run: dict = {"running": False, "ok": None, "code": None,
                                 "output": "", "command": [], "detail": "",
                                 "cancelling": False}
        self.update_cancel: threading.Event | None = None

        # Engine V2 telemetry for the ACTIVITY & PLAN panel (see
        # `note_event` and `engine`): the live phase, the last gather step
        # count, and the most recent harness tool actions.
        self.phase = ""
        self.gather_steps = 0
        self.actions: deque[dict] = deque(maxlen=60)
        # Interleaved engine feed: the live tool-call cards in the Activity
        # pane (bounded; /api/state carries the newest tail, SSE the deltas).
        self.interleaved: deque[dict] = deque(maxlen=120)
        # Specialist routing (#50): the profile/model/tag of the most recent
        # `specialist_routed` event; cleared when a model swap hands the card
        # back to the worker's own model.
        self.specialist: dict = {}
        # Context folds in the current run (the telemetry footer's counter);
        # reset when a fresh run claims the job slot.
        self.folds = 0
        # Live LLM heartbeat: {provider, model, phase, started} while a
        # request is in flight (set by the `llm_start` event, cleared by
        # `call`); the page renders a pulsing indicator with an elapsed timer.
        self.llm_call: dict = {}

    # --- lazy index & deferred thread helpers ----------------------------------

    def _ensure_lazy_index(self) -> None:
        # Lock order: never hold `_lazy_index_lock` while taking `self.lock`
        # (and never take `_lazy_index_lock` under `self.lock`). The lazy lock
        # only guards the pending flag/event; the actual load runs unlocked.
        with self._lazy_index_lock:
            if not self._lazy_index_pending:
                return
            ev = self._lazy_index_event
        if ev is not None and not ev.is_set():
            ev.wait(timeout=30.0)
        with self.lock:
            if not self._lazy_index_pending:
                return
            root = self.root
            cfg = self.cfg
            client = self.client
            cur_idx = self._idx
            cur_agent = self._agent
        loaded_idx = cur_idx
        if loaded_idx is None and root is not None:
            try:
                from .. import index as index_mod
                loaded_idx = index_mod.Index.load(root)
            except _GUI_CORE_ERRORS as exc:
                logger.debug("Could not lazy-load index for %s: %s", root, exc)
                loaded_idx = None
        new_agent = cur_agent
        if loaded_idx is not None and new_agent is None and client is not None and cfg is not None:
            try:
                from ..agent import Agent
                new_agent = Agent(loaded_idx, client, cfg)
            except _GUI_CORE_ERRORS as exc:
                logger.debug("Could not build lazy agent for %s: %s", root, exc)
        with self.lock:
            if self.root == root and self._idx is None and loaded_idx is not None:
                self._idx = loaded_idx
            if self.root == root and self._agent is None and new_agent is not None:
                self._agent = new_agent
            self._lazy_index_pending = False
        if loaded_idx is not None:
            self.apply_index(loaded_idx)
        if ev is not None:
            ev.set()

    @property
    def idx(self):
        if self._lazy_index_pending:
            self._ensure_lazy_index()
        return self._idx

    @idx.setter
    def idx(self, value) -> None:
        self._lazy_index_pending = False
        ev = self._lazy_index_event
        if ev is not None:
            ev.set()
        self._idx = value

    @idx.deleter
    def idx(self) -> None:
        self._lazy_index_pending = False
        ev = self._lazy_index_event
        if ev is not None:
            ev.set()
        self._idx = None

    @property
    def agent(self):
        if self._lazy_index_pending:
            self._ensure_lazy_index()
        return self._agent

    @agent.setter
    def agent(self, value) -> None:
        self._agent = value

    @agent.deleter
    def agent(self) -> None:
        self._agent = None

    def _ensure_threads_loaded(self) -> None:
        if not self._deferred_global_threads:
            return
        with self.lock:
            if not self._deferred_global_threads or self.root is not None:
                self._deferred_global_threads = False
                return
            if self.messages or len(self.threads) > 1:
                self._deferred_global_threads = False
                return
            self._deferred_global_threads = False
        records = load_thread_records(None)
        if not records:
            return
        with self.lock:
            if self.root is None and not self.messages and len(self.threads) <= 1:
                self.threads = {r["id"]: r for r in records}
                self._attach_thread(records[0])

    # --- project open liveness (WP-91101) --------------------------------------

    def begin_project_open(self, started: float | None = None) -> int:
        """Start a new liveness token for an interactive project open."""
        now = time.time()
        with self.lock:
            self._project_open_token = int(
                getattr(self, "_project_open_token", 0) or 0) + 1
            token = self._project_open_token
            self.project_open = {
                "active": True,
                "phase": "loading_config",
                "label": PROJECT_OPEN_LABELS["loading_config"],
                "started": float(started if started is not None else now),
                "heartbeat": now,
                "internal_boot": True,
            }
        return token

    def update_project_open(
        self,
        phase: str | None = None,
        label: str | None = None,
        *,
        token: int | None = None,
        active: bool | None = None,
        touch: bool = True,
    ) -> bool:
        """Advance the project-open phase and/or heartbeat (lock-short)."""
        now = time.time()
        with self.lock:
            if token is not None and int(token) != int(
                    getattr(self, "_project_open_token", 0) or 0):
                return False
            current = getattr(self, "project_open", None)
            if not isinstance(current, dict):
                return False
            po = dict(current)
            if phase is not None:
                phase_s = str(phase)
                po["phase"] = phase_s
                po["label"] = str(
                    label if label is not None
                    else PROJECT_OPEN_LABELS.get(phase_s, phase_s))
            elif label is not None:
                po["label"] = str(label)
            if touch:
                po["heartbeat"] = now
            if active is not None:
                po["active"] = bool(active)
            if not po.get("started"):
                po["started"] = now
            po["internal_boot"] = True
            self.project_open = po
        return True

    def touch_project_open(self, token: int | None = None) -> bool:
        """Refresh the heartbeat while a project open is still active/owned."""
        now = time.time()
        with self.lock:
            if token is not None and int(token) != int(
                    getattr(self, "_project_open_token", 0) or 0):
                return False
            current = getattr(self, "project_open", None)
            if not isinstance(current, dict) or not current.get("active"):
                return False
            po = dict(current)
            po["heartbeat"] = now
            po["internal_boot"] = True
            self.project_open = po
        return True

    def finish_project_open(
        self,
        token: int,
        *,
        phase: str = "ready",
        label: str | None = None,
    ) -> bool:
        """Mark a project open ready (or idle on failure) if still current."""
        if phase == "ready":
            return self.update_project_open(
                "ready",
                label if label is not None else PROJECT_OPEN_LABELS["ready"],
                token=token, active=False, touch=True)
        now = time.time()
        with self.lock:
            if int(token) != int(getattr(self, "_project_open_token", 0) or 0):
                return False
            current = getattr(self, "project_open", None)
            if not isinstance(current, dict):
                return False
            po = dict(current)
            po.update({
                "active": False,
                "phase": "",
                "label": "",
                "heartbeat": now,
                "internal_boot": True,
            })
            self.project_open = po
        return True

    # --- project & index auto-detect --------------------------------------------

    def set_root(self, root: Path | str | None, *,
                 thread_records: list[dict] | None = None) -> None:
        """Adopt a project folder and immediately look for an existing
        `.pedacito/index.db`, so `/api/state` reports the index (count and
        timestamp) the moment the switch starts -- not only after the whole
        open job (config, model probe, index load) has finished. The disk
        read happens outside the lock; only the swap holds it.

        Chat threads follow the project: the outgoing thread is flushed to
        the folder being left, then that folder's saved threads are loaded
        and the most recently updated one becomes the active chat. Opening
        the same root again (a profile switch) keeps the current thread.
        `None` switches to the project-less scope in the per-user state
        folder (`threads/global/`)."""
        meta = detect_index_meta(root)
        new_root = Path(root) if root is not None else None
        with self.lock:
            self._deferred_global_threads = False
            same_root = new_root == self.root
            rec = self.threads.get(self.thread_id)
        if same_root:
            with self.lock:
                self.root = new_root
                self.index_meta = meta
            return
        # Flush to the scope being left. An untouched project-less chat
        # stays unpersisted: opening a project must not litter the state
        # folder with empty conversations.
        if self.root is not None or (rec is not None and rec.get("messages")):
            self.save_active_thread(force=True)
        records = (list(thread_records) if thread_records is not None
                   else load_thread_records(new_root))
        with self.lock:
            self.root = new_root
            self.index_meta = meta
            self._config_error = ""
            self._lazy_index_pending = False
            self._detect_test = ("", "", "", 0.0)
            self._detect_test_stale = False
            self._scrub_cache.clear()
            self._usage_report = None
            self._usage_report_error = ""
            self._usage_report_session_id = ""
            self._usage_report_root = ""
            self._usage_report_root_task_id = ""
            # A project switch must not leak session/run grants -- especially
            # external-read/write directory grants -- into the newly opened folder.
            self.clear_session_grants()
            self._policy_fingerprint = None
            self.threads = {r["id"]: r for r in records}
            if records:
                self._attach_thread(records[0])
            else:
                rec = self._new_thread_locked()
                self.threads[rec["id"]] = rec
                self._attach_thread(rec)
        self._recover_review()

    def apply_index(self, idx) -> None:
        """Refresh the reported index metadata after `STATE.idx` changed.
        Call with the new (or None) index; disk stat runs outside the lock."""
        with self.lock:
            root = self.root
        if idx is not None:
            stamp = 0.0
            if root is not None:
                from .. import index_store
                try:
                    stamp = (Path(root) / index_store.INDEX_DIR
                             / index_store.INDEX_DB_FILE).stat().st_mtime
                except OSError:
                    pass
            fallback = None
            if (getattr(idx, "file_count", None) is None
                    or getattr(idx, "chunk_count", None) is None):
                fallback = detect_index_meta(
                    root if root is not None else getattr(idx, "root", None))
            meta = {
                "indexed": True,
                "files": _index_file_count(
                    idx, fallback["files"] if fallback else None),
                "chunks": _index_chunk_count(
                    idx, fallback["chunks"] if fallback else None),
                "time": stamp,
            }
        else:
            meta = detect_index_meta(root)
        with self.lock:
            self.index_meta = meta
            self._detect_test_stale = True

    def _raw_user_prefs(self, stamp: tuple) -> dict[str, str]:
        """Fault-tolerant TOML read of cosmetic user preferences (`gui_theme`,
        `language`) when full `config_mod.load()` fails (for example, a stale
        `default_profile` pointing at a deleted profile). Cached by `stamp` so
        polling never re-parses disk."""
        with self.lock:
            cached = self._user_raw_prefs
            if cached is not None and cached[0] == stamp:
                return dict(cached[1])
        prefs: dict[str, str] = {}
        try:
            data = tomllib.loads(USER_CONFIG.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            data = {}
        if isinstance(data, dict):
            for key in ("gui_theme", "language", "gui_high_contrast"):
                for container in (data.get("universal"), data):
                    if isinstance(container, dict):
                        val = container.get(key)
                        if isinstance(val, bool) and key == "gui_high_contrast":
                            prefs[key] = "true" if val else "false"
                            break
                        if isinstance(val, str) and val.strip():
                            prefs[key] = val.strip().lower()
                            break
        with self.lock:
            self._user_raw_prefs = (stamp, prefs)
        return dict(prefs)

    def _themes_json_css_scheme(self) -> str:
        """Built-in CSS scheme active in `themes.json` (or project pin), or ''
        when the active theme is a custom palette or unavailable."""
        with self.lock:
            root = self.root
        try:
            active = _cached_active_theme_name(root)
        except (OSError, ValueError, TypeError, RuntimeError, ImportError) as exc:
            logger.debug("Could not load GUI theme preference: %s", exc)
            return ""
        if active in config_mod._ENUM_FIELDS["gui_theme"]:
            return active
        return ""

    def user_theme(self) -> str:
        """The saved `gui_theme`, even with no project open or when an
        unrelated error (such as a deleted `default_profile`) prevents full
        config loading.

        A project-less GUI has no cfg until something loads one, and the
        topbar picker used to reset to the built-in default on every reload.
        Load USER_CONFIG (no hardware probe, no budget warnings, no additive
        upgrade write) and cache it by (mtime, size); `gui_theme` is purely
        cosmetic, so this never touches STATE.cfg or a running job.
        """
        valid_schemes = config_mod._ENUM_FIELDS["gui_theme"]
        with self.lock:
            cfg = self.cfg
        if cfg is not None:
            theme = str(getattr(cfg, "gui_theme", "") or "slate")
            src = (getattr(cfg, "sources", None) or {}).get("gui_theme", "")
            if theme != "slate" or (src and src != "default"):
                return theme
            return self._themes_json_css_scheme() or "slate"
        try:
            st = USER_CONFIG.stat()
            stamp = (st.st_mtime_ns, st.st_size)
        except OSError:
            return self._themes_json_css_scheme() or "slate"
        with self.lock:
            cached_hit = self._user_cfg_stamp == stamp
            cached_cfg = self._user_cfg if cached_hit else None
        if cached_hit:
            if cached_cfg is not None:
                theme = str(getattr(cached_cfg, "gui_theme", "") or "slate")
                src = (getattr(cached_cfg, "sources", None) or {}).get(
                    "gui_theme", "")
                if theme != "slate" or (src and src != "default"):
                    return theme
                return self._themes_json_css_scheme() or "slate"
            raw = self._raw_user_prefs(stamp).get("gui_theme", "")
            if raw in valid_schemes:
                return raw
            return self._themes_json_css_scheme() or "slate"
        try:
            cfg = config_mod.load(root=None, require_hardware=False,
                                  warn_budgets=False,
                                  upgrade_user_config=False)
        except (config_mod.ConfigError, OSError):
            cfg = None
        with self.lock:
            self._user_cfg = cfg
            self._user_cfg_stamp = stamp
        if cfg is not None:
            theme = str(getattr(cfg, "gui_theme", "") or "slate")
            src = (getattr(cfg, "sources", None) or {}).get("gui_theme", "")
            if theme != "slate" or (src and src != "default"):
                return theme
            return self._themes_json_css_scheme() or "slate"
        raw = self._raw_user_prefs(stamp).get("gui_theme", "")
        if raw in valid_schemes:
            return raw
        return self._themes_json_css_scheme() or "slate"

    def user_high_contrast(self) -> bool:
        """The saved `gui_high_contrast`, read like `user_theme()`: the loaded
        config when there is one, else USER_CONFIG through the same
        (mtime, size) cache, so a polling /api/state never re-parses disk."""
        with self.lock:
            cfg = self.cfg
        if cfg is not None:
            return bool(getattr(cfg, "gui_high_contrast", False))
        try:
            st = USER_CONFIG.stat()
        except OSError:
            return False
        return self._raw_user_prefs((st.st_mtime_ns, st.st_size)).get(
            "gui_high_contrast", "") == "true"

    def user_language(self) -> str:
        """The saved `language`, even with no project open or when full
        config loading hits an unrelated ConfigError.

        Mirrors `user_theme()`: reads `STATE.cfg` when loaded, otherwise
        caches USER_CONFIG by (mtime, size) without hardware probes so a
        polling /api/state never re-reads disk. Falls back to OS locale
        (`LC_ALL` / `LC_MESSAGES` / `LANG`) via `i18n.detect_lang` when unset.
        """
        with self.lock:
            cfg = self.cfg
        if cfg is not None:
            return i18n.detect_lang(None, cfg)
        try:
            st = USER_CONFIG.stat()
            stamp = (st.st_mtime_ns, st.st_size)
        except OSError:
            return i18n.detect_lang()
        with self.lock:
            cached_hit = self._user_cfg_stamp == stamp
            cached_cfg = self._user_cfg if cached_hit else None
        if cached_hit:
            if cached_cfg is not None:
                return i18n.detect_lang(None, cached_cfg)
            raw = self._raw_user_prefs(stamp).get("language", "")
            return (i18n.detect_lang(None, SimpleNamespace(language=raw))
                    if raw else i18n.detect_lang())
        try:
            cfg = config_mod.load(root=None, require_hardware=False,
                                  warn_budgets=False,
                                  upgrade_user_config=False)
        except (config_mod.ConfigError, OSError):
            cfg = None
        with self.lock:
            self._user_cfg = cfg
            self._user_cfg_stamp = stamp
        if cfg is not None:
            return i18n.detect_lang(None, cfg)
        raw = self._raw_user_prefs(stamp).get("language", "")
        return (i18n.detect_lang(None, SimpleNamespace(language=raw))
                if raw else i18n.detect_lang())

    def set_profile(self, name: str | None) -> None:
        """Remember the profile picked in the topbar for a project-less GUI.

        With a project open `profile_request` is the profile `open_project`
        re-opens with; without one it is the profile the global config (and a
        standalone Ask) resolves. Invalidate the cached global config so the
        next /api/state poll reflects the choice immediately."""
        with self.lock:
            self.profile_request = str(name or "").strip()
            self.thinking_override = None
            self._global_cfg_stamp = None

    def set_thinking_level(self, level: str | None) -> None:
        """Apply a per-tab thinking-level override in memory (never writes disk)."""
        with self.lock:
            self.thinking_override = level
            if self.cfg is not None:
                apply_thinking_override(self.cfg, level)
            if self._global_cfg is not None:
                apply_thinking_override(self._global_cfg, level)

    def global_config(self, profile: str | None = None):
        """The user's global config, loaded even with no project open.

        `profile` defaults to the topbar selection (`profile_request`); an
        empty string means "let default_profile decide". No hardware probe, no
        budget warnings and no additive config write: /api/state polls this
        once a second. A broken config (or a profile deleted since it was
        selected) falls back to a bare Config instead of taking the GUI down;
        an open project's config still wins via `self.cfg`."""
        with self.lock:
            if self.root is not None and self.cfg is not None:
                return self.cfg
            requested = (self.profile_request if profile is None
                         else str(profile or "").strip())
            override = self.thinking_override
        try:
            st = USER_CONFIG.stat()
            stamp = (st.st_mtime_ns, st.st_size, requested)
        except OSError:
            stamp = (0, 0, requested)
        with self.lock:
            if (self._global_cfg is not None
                    and self._global_cfg_stamp == stamp):
                if override is not None:
                    apply_thinking_override(self._global_cfg, override)
                return self._global_cfg
        try:
            cfg = config_mod.load(root=None, profile=requested or None,
                                  require_hardware=False, warn_budgets=False,
                                  upgrade_user_config=False)
        except (config_mod.ConfigError, OSError):
            try:
                cfg = config_mod.load(root=None, require_hardware=False,
                                      warn_budgets=False,
                                      upgrade_user_config=False)
            except (config_mod.ConfigError, OSError):
                cfg = config_mod.Config()
        if override is not None:
            apply_thinking_override(cfg, override)
        with self.lock:
            self._global_cfg = cfg
            self._global_cfg_stamp = stamp
        return cfg

    _DETECT_TEST_TTL = 60.0

    def _run_detect_test_bg(self, key: tuple[str, str], root: Path, cfg,
                            ev: threading.Event) -> None:
        cmd = ""
        try:
            from .. import testsel
            cmd = str(testsel.detect_test_command(root, cfg) or "")
        except (OSError, ValueError, TypeError, RuntimeError, ImportError) as exc:
            logger.debug("Could not detect test command: %s", exc)
            cmd = ""
        finally:
            with self.lock:
                if self._detect_test_inflight.get(key) is ev:
                    self._detect_test_inflight.pop(key, None)
                cur_explicit = str(getattr(self.cfg, "test_command", "") or "")
                if self.root is not None and (str(self.root), cur_explicit) == key:
                    self._detect_test = (key[0], key[1], cmd, time.time())
                    self._detect_test_stale = False
            ev.set()

    def _schedule_detect_test_bg(self, key: tuple[str, str], root: Path, cfg) -> None:
        with self.lock:
            if key in self._detect_test_inflight:
                return
            ev = threading.Event()
            self._detect_test_inflight[key] = ev
        t = threading.Thread(
            target=self._run_detect_test_bg,
            args=(key, root, cfg, ev),
            daemon=True,
            name="pedacito-detect-test",
        )
        t.start()

    def detected_test_command(self, *, background_cold: bool = False) -> str:
        """The project's detected test command (no run), for the GUI's
        Post-edit verify tooltip. Empty without a project or a detectable
        runner. Uses single-flight + background refresh (stale-while-revalidate)
        so /api/state never blocks HTTP threads on rglob walks."""
        with self.lock:
            root, cfg = self.root, self.cfg
            cached = self._detect_test
            stale_flag = self._detect_test_stale
        if root is None:
            return ""
        explicit = str(getattr(cfg, "test_command", "") or "")
        key = (str(root), explicit)
        now = time.time()
        same_key = cached[0] == key[0] and cached[1] == key[1] and cached[3] > 0.0
        if same_key and not stale_flag and (now - cached[3]) < self._DETECT_TEST_TTL:
            return cached[2]
        if same_key:
            self._schedule_detect_test_bg(key, root, cfg)
            return cached[2]
        if background_cold:
            self._schedule_detect_test_bg(key, root, cfg)
            return ""
        ev: threading.Event | None = None
        is_owner = False
        with self.lock:
            inflight = self._detect_test_inflight.get(key)
            if inflight is not None:
                ev = inflight
            else:
                ev = threading.Event()
                self._detect_test_inflight[key] = ev
                is_owner = True
        if not is_owner and ev is not None:
            ev.wait(timeout=15.0)
            with self.lock:
                c = self._detect_test
                if c[0] == key[0] and c[1] == key[1]:
                    return c[2]
        try:
            from .. import testsel
            cmd = str(testsel.detect_test_command(root, cfg) or "")
        except (OSError, ValueError, TypeError, RuntimeError, ImportError) as exc:
            logger.debug("Could not detect test command: %s", exc)
            cmd = ""
        finally:
            with self.lock:
                if self._detect_test_inflight.get(key) is ev:
                    self._detect_test_inflight.pop(key, None)
                if is_owner:
                    self._detect_test = (key[0], key[1], cmd, time.time())
                    self._detect_test_stale = False
            if ev is not None:
                ev.set()
        return cmd

    def list_backups_cached(self, root: Path | None) -> list:
        """The workspace's backup snapshots, cached by the backups dir's
        `mtime_ns` so the once-a-second `/api/state` poll does not re-walk it.
        A backup/restore/prune changes the dir's mtime and invalidates it."""
        if root is None:
            return []
        d = workspace.state_dir(root, workspace.BACKUP_DIR)
        try:
            st = d.stat()
            stamp = (str(root), st.st_mtime_ns)
        except OSError:
            return []
        with self.lock:
            cached = self._backups_cache
            if cached is not None and cached[0] == stamp:
                return list(cached[1])
        snaps = workspace.list_backups(root)
        with self.lock:
            self._backups_cache = (stamp, list(snaps))
        return snaps

    def scratchpad_path(self) -> Path:
        """A per-user, project-less workspace for New-mode prompt refinement.

        Created on demand; holding it separate from the checkout keeps a
        standalone Refine Prompt (New) from describing whatever folder
        happened to be the process's cwd."""
        p = config_mod.USER_STATE_DIR / "scratchpad"
        p.mkdir(parents=True, exist_ok=True)
        return p

    # --- chat transcript ----------------------------------------------------

    def add_message(self, role: str, text: str = "", **extra) -> dict:
        self._ensure_threads_loaded()
        with self.lock:
            self._mid += 1
            msg = {"id": self._mid, "role": role, "text": text,
                   "time": time.time(), **extra}
            self.messages.append(msg)
            del self.messages[:-MAX_MESSAGES]
            self._msg_revs[self._mid] = 1
            snap = dict(msg)
            rec = self.threads.get(self.thread_id)
            pending_title = ""
            title_rec = None
            title_root = self.root
            if role == "user" and rec is not None and \
                    not rec.get("title_custom") and \
                    not any(m["role"] == "user" for m in self.messages[:-1]):
                title = thread_title_from(text)
                if title:
                    rec["title"] = title
                    pending_title = title
                    title_rec = rec
        if pending_title and title_rec is not None:
            safe_title = _scrub_thread_text(pending_title, title_root)
            if safe_title != pending_title:
                with self.lock:
                    if (title_rec.get("title") == pending_title
                            and not title_rec.get("title_custom")):
                        title_rec["title"] = safe_title
        self.bus.publish("msg_new", msg=snap)
        # a whole new message is always worth persisting; only streaming
        # appends (`append_message`) ride the throttle
        self.save_active_thread(force=True)
        # `save_active_thread(force=True)` mirrors a project thread's new turn
        # into SessionStore, which assigns a durable `trn_...` `turn_id` to this
        # very message dict in place. Return a post-mirror snapshot so callers
        # see the real `turn_id` (LH1 duplicate-current-prompt dedup) instead of
        # the stale pre-mirror `msg:<id>` form.
        with self.lock:
            return dict(msg)

    def append_message(self, mid: int, text: str) -> None:
        if not text:
            return
        with self.lock:
            for m in reversed(self.messages):
                if m["id"] == mid:
                    m["text"] += text
                    self._msg_revs[mid] = self._msg_revs.get(mid, 0) + 1
                    break
            else:
                return
        self.bus.publish("msg_append", id=mid, text=text)
        self.save_active_thread()          # throttled: streaming appends are many

    def set_message(self, mid: int, **fields) -> None:
        with self.lock:
            for m in reversed(self.messages):
                if m["id"] == mid:
                    m.update(fields)
                    self._msg_revs[mid] = self._msg_revs.get(mid, 0) + 1
                    break
            else:
                return
        self.bus.publish("msg_set", id=mid, fields=fields)
        self.save_active_thread()

    def message_text(self, mid: int) -> str:
        """The current text of one message ("" when it is gone)."""
        with self.lock:
            for m in reversed(self.messages):
                if m["id"] == mid:
                    return str(m.get("text") or "")
        return ""

    def messages_snapshot(self) -> list[dict]:
        """A consistent, JSON-safe copy of the chat transcript."""
        self._ensure_threads_loaded()
        with self.lock:
            return [dict(m) for m in self.messages]

    def messages_count(self) -> int:
        """How many transcript rows the chat holds, without copying them."""
        self._ensure_threads_loaded()
        with self.lock:
            return len(self.messages)

    def clear_messages(self) -> None:
        """Empty the current conversation. The thread file stays (this is the
        same chat, restarted from a blank slate); only switching with `new_thread`
        opens another one."""
        with self.lock:
            self.messages.clear()
            self._mid = 0
            self._msg_revs.clear()
            self._scrub_cache.clear()
            rec = self.threads.get(self.thread_id)
            if rec is not None:
                if not rec.get("title_custom"):
                    rec["title"] = default_thread_title()
                # Message ids restart; the SessionStore mirror cursor must too.
                rec["mirrored_max_id"] = 0
        self.bus.publish("msgs_clear")
        self.save_active_thread(force=True)
        self.bus.publish("status")

    def carry_transcript(self, messages: list[dict], title: str = "") -> None:
        """Adopt a conversation from the scope being left into the active
        thread of the scope just opened: a New build's creation turn must
        survive the project switch, so the user sees what was just built in
        the NEW project's session log. The outgoing scope keeps its own
        flushed copy (`set_root` saved it before loading this one).

        Into an empty thread the messages keep their ids (the live SSE stream
        already used them); into a thread that has history they are
        renumbered after it, so ids never collide."""
        msgs = [dict(m) for m in messages if isinstance(m, dict)]
        if not msgs:
            return
        # The carried messages came from another project's thread/SessionStore.
        # Their durable turn/session ids belong to that store; clearing them
        # lets the new project's SessionStore mirror create/link its own
        # session and turn ids (so the usage ledger authorized for the new
        # session resolves instead of 404ing against a foreign id).
        for m in msgs:
            m.pop("turn_id", None)
            m.pop("session_store_id", None)
        safe_named = ""
        if title:
            named = thread_title_from(title)
            if named:
                safe_named = _scrub_thread_text(named, self.root)
        with self.lock:
            rec = self.threads.get(self.thread_id)
            if rec is None:
                return
            if rec["messages"]:
                base = self._mid
                for m in msgs:
                    base += 1
                    m["id"] = base
                self._mid = base
            else:
                self._mid = max((m.get("id", 0) for m in msgs), default=0)
            for m in msgs:
                mid = m.get("id", 0)
                if mid:
                    self._msg_revs[mid] = self._msg_revs.get(mid, 0) + 1
            rec["messages"].extend(msgs)      # IS self.messages (attached)
            if safe_named and not rec.get("title_custom"):
                rec["title"] = safe_named
        self.save_active_thread(force=True)
        self.bus.publish("status")

    def import_session_turns(self, session_id: str, *, branch: str = "") -> dict:
        """Load a `SessionStore` session's turns into a matching or fresh GUI
        thread without clobbering the currently open conversation.

        `POST /api/sessions/<id>/open` and branch-refresh after fork call this:
        - Blocks conflicting live mutations when a job is currently active on
          this tab (`busy=True`).
        - Preserves the outgoing thread and its files/mappings untouched.
        - Reuses a matching thread for `(session_id, branch)` (or an unused
          blank thread) or opens a fresh thread, keeping durable `turn_id`
          mappings and refreshing model context together.
        """
        sid = str(session_id or "").strip()
        req_branch = str(branch or "").strip()
        if not sid:
            return {"ok": False, "detail": "A session id is required."}
        if self.root is None:
            return {"ok": False, "detail": "Open a project first."}
        with self.lock:
            if self.job is not None and self.job.active:
                return {
                    "ok": False,
                    "busy": True,
                    "detail": "A job is currently running; stop it or open a new tab before opening another session.",
                }
        self._ensure_threads_loaded()
        try:
            from .. import session_store
        except (ImportError, OSError) as exc:
            return {"ok": False, "detail": f"SessionStore unavailable: {exc}"}
        try:
            with session_store.SessionStore(self.root, read_only=True) as store:
                sess = store.get_session(sid)
                if sess is None:
                    return {"ok": False, "detail": f"no such session {sid!r}"}
                target_branch = req_branch or str(sess.active_branch or "main")
                turns = store.lineage(sess.session_id, branch_name=target_branch)
                title = sess.title
        except Exception as exc:
            return {"ok": False, "detail": f"{type(exc).__name__}: {exc}"}
        safe_target_title = ""
        if title:
            safe_target_title = _scrub_thread_text(
                thread_title_from(title) or title[:THREAD_TITLE_CHARS],
                self.root)
        # Flush the outgoing thread before switching away, unless it is an
        # untouched blank thread (avoid littering disk with empty JSONs).
        with self.lock:
            cur_rec = self.threads.get(self.thread_id)
            should_flush = bool(
                cur_rec is not None and (
                    cur_rec.get("messages")
                    or cur_rec.get("session_store_id")
                    or cur_rec.get("title_custom")
                )
            )
        if should_flush:
            self.save_active_thread(force=True)
        with self.lock:
            if self.job is not None and self.job.active:
                return {
                    "ok": False,
                    "busy": True,
                    "detail": "A job is currently running; stop it or open a new tab before opening another session.",
                }
            old_rec = self.threads.get(self.thread_id)
            turn_ids_in_branch = {
                t.turn_id for t in turns if t.role in ("user", "assistant")
            }

            def _matches_target(r: dict) -> bool:
                if str(r.get("session_store_id") or "") != sess.session_id:
                    return False
                rb = str(r.get("session_store_branch") or "")
                if rb == target_branch:
                    return True
                if rb == "":
                    r_tids = {
                        m.get("turn_id")
                        for m in (r.get("messages") or [])
                        if m.get("turn_id")
                    }
                    if r_tids and not r_tids.issubset(turn_ids_in_branch):
                        return False
                    if not r_tids:
                        ua_count = sum(
                            1 for m in (r.get("messages") or [])
                            if m.get("role") in ("user", "assistant")
                        )
                        if ua_count > len(turn_ids_in_branch):
                            return False
                    return True
                return False

            target_rec = None
            if old_rec is not None and _matches_target(old_rec):
                target_rec = old_rec
            else:
                candidates = sorted(
                    self.threads.values(),
                    key=lambda r: float(r.get("updated_at") or 0),
                    reverse=True,
                )
                for cand in candidates:
                    if _matches_target(cand):
                        target_rec = cand
                        break
            if target_rec is None:
                if (old_rec is not None
                        and not old_rec.get("messages")
                        and not old_rec.get("session_store_id")
                        and not old_rec.get("title_custom")):
                    target_rec = old_rec
                else:
                    prof = str(old_rec.get("profile") or "") if old_rec else ""
                    target_rec = self._new_thread_locked(profile=prof)
                    self.threads[target_rec["id"]] = target_rec

            existing_by_tid = {
                m["turn_id"]: m
                for m in (target_rec.get("messages") or [])
                if m.get("turn_id")
            }
            new_msgs: list[dict] = []
            for t in turns:
                if t.role not in ("user", "assistant"):
                    continue
                mid = len(new_msgs) + 1
                prev = existing_by_tid.get(t.turn_id)
                if (prev is not None
                        and prev.get("role") == t.role
                        and prev.get("text") == t.content):
                    msg = dict(prev)
                    msg["id"] = mid
                    msg["turn_id"] = t.turn_id
                    msg["session_store_id"] = sess.session_id
                else:
                    msg = {
                        "id": mid,
                        "role": t.role,
                        "text": t.content,
                        "time": t.created_at,
                        "turn_id": t.turn_id,
                        "session_store_id": sess.session_id,
                    }
                    if str(getattr(t, "stop_reason", "") or "").strip():
                        msg["stop_reason"] = str(t.stop_reason)
                new_msgs.append(msg)

            # The store mirrors user/assistant turns, not the review card.
            if target_rec.get("review_ref"):
                for card in target_rec["messages"]:
                    if card.get("role") == "review" and not card.get("outcome"):
                        new_msgs.append(dict(card, id=len(new_msgs) + 1))
            target_rec["messages"][:] = new_msgs
            if safe_target_title and not target_rec.get("title_custom"):
                target_rec["title"] = safe_target_title
            target_rec["session_store_id"] = sess.session_id
            target_rec["session_store_branch"] = target_branch
            target_rec["mirrored_max_id"] = len(new_msgs)
            self._scrub_cache = {
                k: v for k, v in self._scrub_cache.items()
                if k[0] != target_rec["id"]
            }
            self._attach_thread(target_rec)
            # Refresh model context together with the visible branch so stale
            # gather/conversation state never bleeds across branches or sessions.
            if self._agent is not None:
                try:
                    self._agent._messages = []
                    self._agent.gathered_source = ""
                    self._agent._failed_hypotheses = []
                except Exception:
                    pass
            imported = len(new_msgs)
            out_tid = target_rec["id"]
        self._recover_review()
        self.clear_session_grants()
        self.bus.publish("msgs_clear")
        self.save_active_thread(force=True)
        self.bus.publish("status")
        return {
            "ok": True,
            "session_id": sess.session_id,
            "branch": target_branch,
            "thread_id": out_tid,
            "turns": imported,
        }

    def reset_threads(self) -> None:
        """Forget every in-memory chat after `pedacito reset` deleted
        `.pedacito/`. A single fresh thread opens; nothing is written until
        the next message, so the reset leaves the state folder clean."""
        with self.lock:
            rec = self._new_thread_locked()
            self.threads = {rec["id"]: rec}
            self._attach_thread(rec)
        self.clear_session_grants()
        self.bus.publish("msgs_clear")
        self.bus.publish("status")

    def _new_thread_locked(self, profile: str = "") -> dict:
        """Build a fresh unsaved thread record. Caller holds `self.lock`."""
        now = time.time()
        return {"id": uuid.uuid4().hex, "title": default_thread_title(),
                "created_at": now, "updated_at": now, "profile": profile,
                "title_custom": False, "session_store_id": "",
                "session_store_branch": "",
                "mirrored_max_id": 0, "last_turn_failure": None,
                "messages": []}

    def _attach_thread(self, rec: dict) -> None:
        """Point the live transcript at a thread record. Caller holds `self.lock`."""
        store_sid = str(rec.get("session_store_id") or "")
        if store_sid != self._usage_report_session_id:
            self._usage_report = None
            self._usage_report_error = ""
            self._usage_report_session_id = store_sid
            self._usage_report_root = ""
            self._usage_report_root_task_id = ""
        self.thread_id = rec["id"]
        self.messages = rec["messages"]
        self.review_queue = rec.get("_review_queue") or _GuiReviewQueue(self)
        rec["_review_queue"] = self.review_queue
        self.review = rec.get("_review")
        if self.review is not None:
            self.review.mid = self._review_message_id(self.review.id)
        self._mid = max((m.get("id", 0) for m in self.messages), default=0)
        self._msg_revs = {
            int(m.get("id", 0) or 0): 1
            for m in self.messages
            if m.get("id") is not None
        }
        failure = rec.get("last_turn_failure")
        self.last_turn_failure = failure if isinstance(failure, dict) else None
        self._sync_cfg_parent_store_id_locked()
        # A thread switch is a turn boundary: clear the thread-local
        # auto-classifier fallback taint so a poisoned step cannot quarantine
        # the next clean thread (WP-9022b).
        try:
            from .. import auto_classifier
            auto_classifier.reset_thread_taint()
        except Exception:
            pass

    def _load_threads(self, *, start_fresh: bool = False) -> None:
        """Restore the current scope's saved threads (used at startup);
        falls back to one fresh in-memory thread when there is nothing to
        load. With no project open the scope is the per-user global folder.

        When ``start_fresh=True`` (used for a new GUI session tab), the saved
        threads remain available in ``self.threads`` for sidebar history and
        switching, while the tab starts on a fresh empty active thread so it
        never copies or overwrites another tab's conversation."""
        records = load_thread_records(self.root)
        with self.lock:
            self.threads = {r["id"]: r for r in records}
            if records and not start_fresh:
                self._attach_thread(records[0])
            else:
                rec = self._new_thread_locked()
                self.threads[rec["id"]] = rec
                self._attach_thread(rec)
        self._recover_review()

    def _snapshot_thread_locked(self, rec: dict) -> dict:
        """Take a fast raw snapshot of a thread record under `self.lock` with
        zero regex scrubbing. Caller holds `self.lock`."""
        raw_msgs = [
            (dict(m), self._msg_revs.get(int(m.get("id", 0) or 0), 0))
            for m in rec["messages"]
        ]
        failure = rec.get("last_turn_failure")
        if not isinstance(failure, dict):
            failure = None
        else:
            failure = copy.deepcopy(failure)
        return {
            "id": rec["id"],
            "title": rec["title"],
            "created_at": rec["created_at"],
            "updated_at": rec["updated_at"],
            "profile": rec.get("profile", ""),
            "title_custom": bool(rec.get("title_custom")),
            "session_store_id": str(rec.get("session_store_id") or ""),
            "session_store_branch": str(rec.get("session_store_branch") or ""),
            "mirrored_max_id": int(rec.get("mirrored_max_id") or 0),
            "last_turn_failure": failure,
            "review_ref": rec.get("review_ref", ""),
            "raw_messages": raw_msgs,
        }

    def _build_thread_payload_unlocked(self, snap: dict,
                                       root: Path | None) -> dict:
        """Scrub a raw thread snapshot OUTSIDE `self.lock`, reusing cached
        scrubbed copies keyed by `(thread_id, msg_id)` -> `(rev, root, len)`
        so streaming never re-scrubs hundreds of prior messages every second."""
        tid = snap["id"]
        root_key = str(root) if root is not None else ""
        msgs: list[dict] = []
        for m, rev in snap["raw_messages"]:
            mid = int(m.get("id", 0) or 0)
            text = str(m.get("text") or "")
            cache_key = (tid, mid)
            stamp = (rev, root_key, len(text))
            cached = self._scrub_cache.get(cache_key)
            if cached is not None and cached[0] == stamp:
                msgs.append(cached[1])
                continue
            row = {
                "role": m.get("role"),
                "content": _scrub_thread_text(text, root),
                "ts": m.get("time"),
            }
            for k in _THREAD_MSG_EXTRA_KEYS:
                if k in m and m[k] is not None:
                    if k in ("turn_id", "session_store_id"):
                        row[k] = str(m[k])
                    else:
                        row[k] = _scrub_thread_value(m[k], root)
            if len(self._scrub_cache) > MAX_MESSAGES * 2:
                self._scrub_cache.clear()
            self._scrub_cache[cache_key] = (stamp, row)
            msgs.append(row)
        title_raw = str(snap["title"] or "")
        title_key = (tid, "title")
        title_stamp = (0, root_key, len(title_raw), title_raw)
        cached_title = self._scrub_cache.get(title_key)
        if cached_title is not None and cached_title[0] == title_stamp:
            safe_title = cached_title[1]
        else:
            safe_title = _scrub_thread_text(title_raw, root)
            self._scrub_cache[title_key] = (title_stamp, safe_title)
        failure = snap["last_turn_failure"]
        return {
            "id": tid,
            "title": safe_title,
            "created_at": snap["created_at"],
            "updated_at": snap["updated_at"],
            "profile": snap["profile"],
            "title_custom": snap["title_custom"],
            "session_store_id": snap["session_store_id"],
            "session_store_branch": snap.get("session_store_branch", ""),
            "mirrored_max_id": snap["mirrored_max_id"],
            "review_ref": snap["review_ref"],
            "last_turn_failure": _scrub_thread_value(failure, root)
                if failure is not None else None,
            "messages": msgs,
        }

    def _thread_payload_locked(self, rec: dict) -> dict:
        """Compatibility helper: build the scrubbed JSON payload for `rec`."""
        snap = self._snapshot_thread_locked(rec)
        return self._build_thread_payload_unlocked(snap, self.root)

    def _write_thread_file(self, payload: dict, root: Path | None = None,
                           *, use_state_root: bool = False) -> None:
        """Persist one thread payload atomically (temp file + rename, so a
        crash mid-save cannot truncate a conversation). Writes to the snapshotted
        `root` (or the current `self.root` when `use_state_root` is True)."""
        if use_state_root:
            with self.lock:
                root = self.root
        if _is_store_session_deleted(root, payload.get("session_store_id")):
            return
        path = threads_dir(root) / (payload["id"] + ".json")
        with self._thread_io:            # serialize writers; never hold `lock` during I/O
            with self.lock:
                if self.root == root and self.threads and payload["id"] not in self.threads:
                    return
            if _is_store_session_deleted(root, payload.get("session_store_id")):
                return
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                fileio.write_bytes(
                    path,
                    json.dumps(payload, ensure_ascii=False, indent=1).encode(
                        "utf-8"))
                self._thread_save_error = None
            except OSError as exc:
                # Atomic writes use a new random temporary filename each
                # time. Report once per failure episode, still retry every save.
                key = (path, type(exc), exc.errno, exc.strerror or str(exc))
                if key != self._thread_save_error:
                    self._thread_save_error = key
                    sys.stderr.write("[gui] could not save thread %s: %s\n" % (path, exc))

    def save_active_thread(self, force: bool = False) -> None:
        """Persist the active thread to `<root>/.pedacito/gui/threads/<id>.json`,
        or to the per-user `threads/global/` folder while no project is open.
        Streaming appends are throttled to ~1/s; the save on job end is forced.
        Scrubbing runs OUTSIDE `self.lock` so streaming never blocks readers."""
        now = time.monotonic()
        with self.lock:
            tid = self.thread_id
            rec = self.threads.get(tid)
            if rec is None:
                return
            if not force and (now - self._last_thread_save) < 1.0:
                return
            self._last_thread_save = now
            rec["updated_at"] = time.time()
            root = self.root
            snap = self._snapshot_thread_locked(rec)
        payload = self._build_thread_payload_unlocked(snap, root)
        self._write_thread_file(payload, root=root)
        if force:
            # CORE-05: mirror this thread's user/assistant turns into the
            # unified SessionStore on each forced save (a new message or a job
            # end), so CLI/TUI resume and the GUI Sessions sidebar see them.
            self._mirror_to_session_store()

    def _mirror_to_session_store(self) -> None:
        """Mirror user + final assistant turns into `SessionStore(self.root)`.

        One durable `mode="gui"` session per thread (its id rides the thread
        record), so `pdc tree` / `pdc sessions` / `/resume`, the GUI Sessions
        sidebar and the `@session:` picker all see GUI conversations (CORE-05).
        Persists `session_store_id`, `session_store_branch`, `mirrored_max_id`,
        and durable per-message `turn_id` back to the thread JSON so a restart
        never creates duplicate sessions or loses turn mappings, and never
        resurrects a deleted store session.
        """
        with self.lock:
            root = self.root
        if root is None:
            return
        try:
            from .. import session_store
        except (ImportError, OSError) as exc:
            logger.debug("SessionStore unavailable for mirror: %s", exc)
            return
        with self._mirror_lock:
            with self.lock:
                tid = self.thread_id
                rec = self.threads.get(tid)
                if rec is None:
                    return
                max_id = int(rec.get("mirrored_max_id") or 0)
                new_turns: list[tuple] = []
                highest_id = max_id
                for m in rec["messages"]:
                    mid = int(m.get("id", 0) or 0)
                    highest_id = max(highest_id, mid)
                    role = str(m.get("role") or "")
                    text = str(m.get("text") or "").strip()
                    if role not in ("user", "assistant") or not text:
                        continue
                    if mid > max_id and not m.get("turn_id"):
                        # WP-9902: carry real metered token/cost usage onto the
                        # persisted assistant turn (user turns stay unmetered).
                        tokens_in = tokens_out = 0
                        cost_usd = 0.0
                        stop_reason = ""
                        if role == "assistant":
                            stop_reason = str(
                                m.get("stop_reason")
                                or m.get("abort_stop_reason") or "").strip()
                            stats = m.get("stats")
                            if isinstance(stats, dict):
                                try:
                                    tokens_in = int(
                                        stats.get("tokens_in")
                                        or stats.get("prompt_tokens") or 0)
                                    tokens_out = int(
                                        stats.get("tokens_out")
                                        or stats.get("completion_tokens") or 0)
                                    cost_usd = float(
                                        stats.get("cost")
                                        or stats.get("cost_usd") or 0.0)
                                except (TypeError, ValueError):
                                    tokens_in = tokens_out = 0
                                    cost_usd = 0.0
                                if not stop_reason:
                                    stop_reason = str(
                                        stats.get("stop_reason") or "").strip()
                        new_turns.append(
                            (mid, role, text, tokens_in, tokens_out, cost_usd,
                             stop_reason))
                if not new_turns:
                    return
                # WP-9704: every mirrored turn records the effective model and
                # profile so sessions.db is never blank/model-less.
                eff_cfg = self.cfg
                eff_model = str(
                    getattr(eff_cfg, "model", "") or
                    getattr(self, "model_override", "") or "")
                eff_profile = str(
                    getattr(eff_cfg, "active_profile", "") or
                    getattr(self, "profile_request", "") or
                    rec.get("profile") or "")
                raw_title = (str(rec.get("title") or "").strip()
                             or thread_title_from(new_turns[0][2]) or default_thread_title())
                if rec.get("title_custom"):
                    title = raw_title
                else:
                    title = (session_store.clean_session_title(
                        raw_title, max_len=THREAD_TITLE_CHARS) or raw_title)
                old_sid = str(rec.get("session_store_id") or "")
                branch_name = str(rec.get("session_store_branch") or "")
                sid = old_sid
                root = self.root
            if root is None:
                return
            if old_sid and _is_store_session_deleted(root, old_sid):
                return
            created_turns: list[tuple[int, str]] = []
            try:
                with session_store.SessionStore(root) as store:
                    if sid:
                        sess = store.get_session(sid)
                        if sess is None:
                            # Never resurrect a previously-linked SessionStore
                            # conversation that was deleted from the store.
                            _mark_store_session_deleted(root, sid)
                            return
                        if not branch_name:
                            branch_name = str(sess.active_branch or "main")
                    else:
                        init_meta: dict[str, Any] = {
                            "gui_tab_id": str(getattr(self, "session_id", "") or ""),
                            "gui_thread_id": str(tid or ""),
                            "model": eff_model,
                            "profile": eff_profile,
                        }
                        cur_st = self._current_persist_status()
                        if cur_st:
                            init_meta["last_status"] = cur_st
                        sess = store.create_session(
                            title=title,
                            mode="gui",
                            metadata=init_meta,
                        )
                        sid = sess.session_id
                        branch_name = str(sess.active_branch or "main")
                    if _is_store_session_deleted(root, sid):
                        return
                    for (mid, role, text, tok_in, tok_out, cost_usd,
                         stop_reason) in new_turns:
                        turn = store.append_turn(
                            sid, role, text,
                            branch_name=branch_name or None,
                            model=eff_model,
                            profile=eff_profile,
                            tokens_in=int(tok_in or 0),
                            tokens_out=int(tok_out or 0),
                            cost_usd=float(cost_usd or 0.0),
                            stop_reason=stop_reason,
                        )
                        created_turns.append((mid, turn.turn_id))
            except Exception as exc:
                logger.debug("Could not mirror GUI turns into SessionStore: %s", exc)
                return
            snap = None
            bus_updates: list[tuple[int, str, str]] = []
            with self.lock:
                rec = self.threads.get(tid)
                if rec is None or _is_store_session_deleted(root, sid):
                    return
                turn_map = dict(created_turns)
                msg_changed = False
                for m in rec["messages"]:
                    mid = int(m.get("id", 0) or 0)
                    t_id = turn_map.get(mid)
                    if t_id:
                        m["turn_id"] = t_id
                        m["session_store_id"] = sid
                        self._msg_revs[mid] = self._msg_revs.get(mid, 0) + 1
                        bus_updates.append((mid, t_id, sid))
                        msg_changed = True
                new_max = max(
                    max_id, highest_id,
                    max((m.get("id", 0) for m in rec["messages"]), default=0))
                if (msg_changed
                        or rec.get("session_store_id") != sid
                        or rec.get("session_store_branch") != branch_name
                        or rec.get("mirrored_max_id") != new_max):
                    rec["session_store_id"] = sid
                    rec["session_store_branch"] = branch_name
                    rec["mirrored_max_id"] = new_max
                    self._sync_cfg_parent_store_id_locked()
                    snap = self._snapshot_thread_locked(rec)
            if snap is not None:
                payload = self._build_thread_payload_unlocked(snap, root)
                self._write_thread_file(payload, root=root)
            for mid, t_id, store_sid in bus_updates:
                self.bus.publish("msg_set", id=mid,
                                 fields={"turn_id": t_id,
                                         "session_store_id": store_sid})

    def record_turn_failure(self, ledger: dict | None) -> None:
        """Set (or clear) the persisted turn-failure ledger on the active thread.

        The in-memory `last_turn_failure` and the thread record stay in step, and
        a non-empty ledger is persisted immediately so a follow-up turn in the
        same thread -- even after a GUI restart -- sees why the run failed (E-03).
        """
        failure = ledger if isinstance(ledger, dict) else None
        with self.lock:
            self.last_turn_failure = failure
            rec = self.threads.get(self.thread_id)
            if rec is not None:
                rec["last_turn_failure"] = failure
        if failure is not None:
            self.save_active_thread(force=True)

    def rename_thread(self, tid: str, title: str) -> str | None:
        """Give a thread a hand-picked name and mark it `title_custom`, so no
        automatic title update ever overwrites it again. Persists immediately
        (also for a thread that is not the active chat). Returns the new title,
        or None when the thread does not exist / the title is blank."""
        self._ensure_threads_loaded()
        title = re.sub(r"\s+", " ", str(title or "")).strip()
        if len(title) > THREAD_RENAME_CHARS:
            title = title[:THREAD_RENAME_CHARS].rstrip()
        if not title:
            return None
        root = self.root
        title = _scrub_thread_text(title, root)
        with self.lock:
            rec = self.threads.get(tid)
            if rec is None:
                return None
            root = self.root
            rec["title"] = title
            rec["title_custom"] = True
            snap = self._snapshot_thread_locked(rec)
        payload = self._build_thread_payload_unlocked(snap, root)
        self._write_thread_file(payload, root=root)
        self.bus.publish("status")
        return title

    def _threads_summary_locked(self) -> list:
        """The project's threads for the switcher, newest updated first.
        Caller holds `self.lock`."""
        items = [{
            "id": rec["id"], "title": rec.get("title", ""),
            "created_at": rec["created_at"], "updated_at": rec["updated_at"],
            "profile": rec.get("profile", ""),
            "title_custom": bool(rec.get("title_custom")),
            "message_count": len(rec["messages"]),
            "active": rec["id"] == self.thread_id,
        } for rec in self.threads.values()]
        items.sort(key=lambda it: it["updated_at"], reverse=True)
        return items

    def threads_summary(self) -> list:
        self._ensure_threads_loaded()
        with self.lock:
            return self._threads_summary_locked()

    def new_thread(self, profile: str = "") -> str:
        """Start a fresh conversation in this project and return its id. The
        previous thread stays saved in the folder."""
        self._ensure_threads_loaded()
        self.save_active_thread(force=True)
        with self.lock:
            rec = self._new_thread_locked(profile)
            self.threads[rec["id"]] = rec
            self._attach_thread(rec)
        self.clear_session_grants()
        self.save_active_thread(force=True)
        self.bus.publish("msgs_clear")
        self.bus.publish("status")
        return rec["id"]

    def select_thread(self, tid: str) -> bool:
        """Make a saved thread of this project the active conversation.
        False when there is no thread with that id."""
        self._ensure_threads_loaded()
        with self.lock:
            if tid == self.thread_id:
                return True
        self.save_active_thread(force=True)
        with self.lock:
            rec = self.threads.get(tid)
            if rec is None:
                return False
            self._attach_thread(rec)
        self._recover_review()
        self.clear_session_grants()
        self.bus.publish("msgs_clear")
        self.bus.publish("status")
        return True

    def delete_thread(self, tid: str) -> bool:
        """Forget a thread and remove its file (project or project-less).
        Deleting the active one opens the most recent survivor, or a fresh
        chat when nothing is left."""
        self._ensure_threads_loaded()
        path = None
        with self.lock:
            rec = self.threads.pop(tid, None)
            if rec is None:
                return False
            path = threads_dir(self.root) / (tid + ".json")
            was_active = tid == self.thread_id
            if was_active:
                if self.threads:
                    self._attach_thread(max(self.threads.values(),
                                            key=lambda r: r["updated_at"]))
                else:
                    fresh = self._new_thread_locked()
                    self.threads[fresh["id"]] = fresh
                    self._attach_thread(fresh)
        if path is not None:
            with self._thread_io:
                try:
                    path.unlink()
                except FileNotFoundError:
                    pass
                except OSError as exc:
                    sys.stderr.write("[gui] could not delete thread %s: %s\n"
                                     % (path, exc))
        if was_active:
            self._recover_review()
            self.bus.publish("msgs_clear")
        self.bus.publish("status")
        return True

    # --- terminal -----------------------------------------------------------

    def term_write(self, text: str) -> None:
        if not text:
            return
        with self.lock:
            self.term = (self.term + text)[-MAX_TERM_CHARS:]
        self.bus.publish("term", text=text)

    def term_clear(self) -> None:
        with self.lock:
            self.term = ""
        self.bus.publish("term_clear")

    # --- jobs ---------------------------------------------------------------

    @property
    def active_thread_store_id(self) -> str:
        """The SessionStore `ses_...` id linked to the active thread (or '')."""
        with self.lock:
            return str(
                (self.threads.get(self.thread_id) or {}).get("session_store_id")
                or ""
            )

    def _sync_cfg_parent_store_id_locked(self) -> None:
        """Expose the active thread's SessionStore id and GUI tab id on
        ``self.cfg`` so child subagents spawned during a run can link back to
        the exact parent SessionStore record. Caller holds ``self.lock``."""
        cfg = self.cfg
        if cfg is None:
            return
        sid = str(
            (self.threads.get(self.thread_id) or {}).get("session_store_id")
            or ""
        )
        tab_id = str(getattr(self, "session_id", "") or "")
        try:
            cfg._parent_store_id = sid
            cfg._parent_tab_id = tab_id
        except (AttributeError, TypeError):
            pass

    def _current_persist_status(self) -> str:
        """Best-effort current normalized status suitable for persisting as
        ``last_status`` on the active thread's ``SessionStore`` session, or
        ``''`` when idle."""
        if self.pending_permission is not None or self._perm_slots:
            return "waiting_permission"
        rv = self.review
        if rv is not None and not rv.outcome and not rv.done.is_set():
            return "waiting_review"
        rq = self.review_queue
        if rq is not None:
            try:
                if rq.pending_reviews():
                    return "waiting_review"
            except Exception:
                pass
        if self.rate_limit:
            return "paused_rate_limit"
        job = self.job
        if job is not None and job.active:
            if job_is_internal_boot(job, self):
                return ""
            return "running"
        if self.last_job_terminal_status == "cancelled":
            return "stopped"
        if self.last_job_error or self.last_job_terminal_status in (
            "failed", "blocked", "partial"
        ):
            return "failed"
        if self.last_job_done:
            return "done"
        return ""

    def _persist_session_status(self, status: str) -> None:
        """Persist ``last_status`` into the active thread's ``SessionStore``
        metadata. Best-effort: runs outside ``self.lock``, never raises."""
        norm = normalize_session_status(status)
        if not norm:
            return
        with self.lock:
            if norm == "running":
                active_job = self.job
                if (active_job is not None and active_job.active
                        and job_is_internal_boot(active_job, self)):
                    return
            root = self.root
            rec = self.threads.get(self.thread_id)
            ref = (rec or {}).get("review_ref", "")
            if ref and norm in ("running", "done", "idle"):
                norm = "waiting_review"
            sid = (
                str(rec.get("session_store_id") or "")
                if isinstance(rec, dict)
                else ""
            )
        if root is None or not sid or _is_store_session_deleted(root, sid):
            return
        try:
            from .. import session_store
            with session_store.SessionStore(root) as store:
                store.update_session_metadata(
                    sid, {"last_status": norm, "review_ref": ref})
        except Exception as exc:
            logger.debug(
                "Could not persist session status %r for %s: %s",
                norm, sid, exc,
            )

    def begin_job(self, kind: str, title: str) -> Job | None:
        """Claim the single job slot; None while another job is running."""
        with self.lock:
            if self.job is not None and self.job.active:
                return None
            self._job_counter += 1
            self.job = Job(self._job_counter, kind, title)
            self._sync_cfg_parent_store_id_locked()
            self.error, self.note = "", ""
            self._clear_stall_locked()
            self.last_job_error, self.last_job_done = "", False
            self.last_job_terminal_status = ""
            # A new job supersedes any prior resumable-run notice.
            self.resumable_run = None
            self.updated_at = time.time()
            # "Allow for Run" grants are scoped to one run; a leftover modal
            # from a cancelled job must never block the next one.
            self.run_allow.clear()
            stale = list(self._perm_slots)
            for pid in stale:
                slot = self._perm_slots.pop(pid)
                slot["decision"] = "deny"
                slot["event"].set()
            self.pending_permission = None
            if kind in RUN_KINDS:      # a fresh run starts the telemetry afresh
                self.phase = "gather"
                self.gather_steps = 0
                self.actions.clear()
                self.interleaved.clear()
                self.folds = 0
                self.llm_call = {}
            job = self.job
        # Interactive idle compaction (time.monotonic()): compact the shared
        # agent's stored conversation once it has been idle for
        # idle_compact_seconds, then stamp this job as activity.
        agent = self.agent
        if agent is not None and kind in RUN_KINDS:
            try:
                agent.idle_compact_if_due()
                agent.mark_activity()
            except (AttributeError, TypeError, RuntimeError) as exc:
                logger.debug("Could not mark agent activity: %s", exc)
                pass
        internal_boot = job_is_internal_boot(job, self)
        if not internal_boot:
            self._persist_session_status("running")
        self.bus.publish("job", job=job.id, state="start", kind=kind,
                         title=title, internal_boot=internal_boot)
        return job

    def _update_resumable_run_locked(self, job: Job) -> None:
        """Record explicit-only resume metadata for an interrupted run.

        Caller holds ``self.lock``. Never spawns or replays anything; only
        publishes descriptive state the UI can render behind a Resume button.
        """
        term = str(getattr(job, "terminal_status", "") or "")
        if term in ("", "success", "waiting_review"):
            self.resumable_run = None
            return
        rr = getattr(self, "retry_request", None)
        if not (isinstance(rr, tuple) and len(rr) == 2
                and isinstance(rr[1], dict)):
            # Without a stored accepted request there is nothing safe to
            # resume; do not advertise a phantom Resume action.
            self.resumable_run = None
            return
        _ctx, body = rr
        meta = {
            "available": True,
            "requires_explicit_action": True,
            "kind": str(getattr(job, "kind", "") or ""),
            "title": str(getattr(job, "title", "") or ""),
            "terminal_status": term,
            "reason": str(getattr(job, "stop_reason", "") or term),
            "mode": str(body.get("mode") or getattr(job, "kind", "") or ""),
        }
        self.resumable_run = meta

    def resumable_run_state(self) -> dict:
        """Public resumable-run descriptor; never triggers resume itself."""
        with self.lock:
            meta = dict(self.resumable_run) if isinstance(
                self.resumable_run, dict) else {}
        out = {
            "available": bool(meta.get("available")),
            "requires_explicit_action": True,
            "kind": str(meta.get("kind") or ""),
            "title": str(meta.get("title") or ""),
            "terminal_status": str(meta.get("terminal_status") or ""),
            "reason": str(meta.get("reason") or ""),
            "mode": str(meta.get("mode") or ""),
        }
        return out

    def _clear_stall_locked(self) -> bool:
        """Drop any visible stall note and clear in-place stall rows.
        Caller holds ``self.lock``. Returns True when something changed."""
        changed = False
        note = str(getattr(self, "note", "") or "")
        if note.startswith("waiting on model / uncalibrated profile"):
            self.note = ""
            changed = True
        for m in getattr(self, "messages", None) or []:
            if m.get("kind") != "stall":
                continue
            if m.get("text") or not m.get("cleared"):
                m["text"] = ""
                m["cleared"] = True
                mid = int(m.get("id", 0) or 0)
                if mid:
                    self._msg_revs[mid] = self._msg_revs.get(mid, 0) + 1
                changed = True
        return changed

    def end_job(self, job: Job, error: str = "") -> None:
        settled = ""
        pending = bool(self.review_queue.pending_reviews())
        stall_cleared = False
        internal_boot = False
        subagents_settled = False
        with self.lock:
            job.active = False
            job.done_event.set()
            if self.job is not job:
                return
            internal_boot = job_is_internal_boot(job, self)
            self.llm_call = {}      # no request outlives its job's indicator
            stall_cleared = self._clear_stall_locked()
            # WP-91103A: no nested subagent card outlives its parent's run as
            # "running" with a live Cancel action -- every still-active child
            # settles honestly (interrupted when stopped, failed on an error).
            subagents_settled = self._reconcile_subagents_locked(
                job,
                "interrupted" if job.cancelled else "failed",
                error or ("cancelled" if job.cancelled else "parent run ended"),
            )
            if job.cancelled:
                job.stop_reason = job.stop_reason or "Stopped by user"
                job.stream_phase = "stopped"
            if error:
                self.error = error
            # Canonical terminal outcome (W089): the worker sets
            # `job.terminal_status` explicitly (nonzero Auto -> "failed"); this
            # is the fallback for every other job so history/notifications/
            # queue draining see one true verdict.
            if not job.terminal_status:
                job.terminal_status = ("cancelled" if job.cancelled
                                       else "failed" if error else "success")
            pending = pending or bool(self.review and not self.review.outcome)
            if pending and job.terminal_status == "success":
                job.terminal_status = "waiting_review"
            self.last_job_error = str(error or "")
            # A nonzero Auto exit (W089) is a failed run even with no error
            # string: the tab badge and attention state must never call it done.
            self.last_job_done = (
                not pending and not error and not job.cancelled
                and job.terminal_status not in ("failed", "blocked", "partial"))
            self.last_job_terminal_status = job.terminal_status
            job_budget_mode = str(getattr(job, "budget_mode", "") or "")
            if job_budget_mode:
                self.last_budget_mode = job_budget_mode
                self.last_receipt_path = str(
                    getattr(job, "receipt_path", "") or "")
            if getattr(job, "_usage_report", None) is not None:
                self._usage_report = usage_summary_projection(job._usage_report)
                self._usage_report_error = str(
                    getattr(job, "_usage_report_error", "") or "")
                self._usage_report_session_id = str(
                    getattr(job, "_usage_session_id", "") or "")
                self._usage_report_root = str(
                    getattr(job, "_usage_root", "") or "")
                self._usage_report_root_task_id = str(
                    getattr(job, "_usage_root_task_id", "") or "")
            self.updated_at = time.time()
            if job.kind in RUN_KINDS:
                self.phase = "waiting_review" if pending else "done"
                self.run_allow.clear()
                self._update_resumable_run_locked(job)
            if job.kind == "new" and job.project_root:
                self.new_project_root = job.project_root
            if pending:
                settled = "waiting_review"
            elif self.rate_limit and job.terminal_status == "blocked":
                settled = "paused_rate_limit"
            elif job.cancelled or job.terminal_status == "cancelled":
                settled = "stopped"
            elif error or job.terminal_status in ("failed", "blocked", "partial"):
                settled = "failed"
            else:
                settled = "done"
        if settled and not internal_boot:
            self._persist_session_status(settled)
        if stall_cleared:
            self.bus.publish("status")
        if subagents_settled:
            # Push the settled nested cards so the UI drops every stale
            # "running" badge / Cancel action the moment the parent ends.
            try:
                self.bus.publish(
                    "subagent", job=job.id,
                    subagents=[dict(x) for x in job.subagents])
            except Exception:
                pass
        self.bus.publish("job", job=job.id, state="end", kind=job.kind,
                         error=error, project_root=job.project_root,
                         terminal_status=job.terminal_status,
                         internal_boot=internal_boot)

    def cancel_waiters(self, reason: str = "Stopped by user") -> None:
        """Immediately wake all blocked wait events (_perm_slots, _answers,
        and pending review.done) so Stop never stalls behind an open prompt."""
        try:
            self.deny_all_permissions(reason)
        except Exception:
            pass
        with self.lock:
            answer_slots = list(self._answers.values())
            rv = self.review
            rq = getattr(self, "review_queue", None)
        for slot in answer_slots:
            try:
                slot["answer"] = ""
                slot["event"].set()
            except Exception:
                pass
        if rv is not None and not rv.outcome:
            try:
                self._finish_review(rv, "cancelled", reason, discard=True)
            except Exception:
                try:
                    rv.done.set()
                except Exception:
                    pass
        if rq is not None:
            try:
                for staged in rq.pending_reviews():
                    rq.decide(staged.review_id, "reject")
            except Exception:
                pass

    def force_end_cancelled_job(self, job: Job, reason: str = "") -> bool:
        """Force-release a cancelled job whose worker failed to unwind, so the
        Stop button and composer input are never permanently locked."""
        with self.lock:
            if self.job is not job or not job.active or not job.cancelled:
                return False
            self.job = None
            job.active = False
            job.done_event.set()
            self.llm_call = {}
            stall_cleared = self._clear_stall_locked()
            # WP-91103A: a detached cancelled job settles its nested subagent
            # cards too -- nothing can stay "running" once the run is over.
            subagents_settled = self._reconcile_subagents_locked(
                job, "interrupted", reason or "cancelled by user")
            self.rate_limit = None
            self.last_job_error = reason or "Stopped by user (worker detached)."
            self.last_job_done = False
            job.terminal_status = "cancelled"
            self.last_job_terminal_status = job.terminal_status
            job_budget_mode = str(getattr(job, "budget_mode", "") or "")
            if job_budget_mode:
                self.last_budget_mode = job_budget_mode
                self.last_receipt_path = str(
                    getattr(job, "receipt_path", "") or "")
            if getattr(job, "_usage_report", None) is not None:
                self._usage_report = usage_summary_projection(job._usage_report)
                self._usage_report_error = str(
                    getattr(job, "_usage_report_error", "") or "")
                self._usage_report_session_id = str(
                    getattr(job, "_usage_session_id", "") or "")
                self._usage_report_root = str(
                    getattr(job, "_usage_root", "") or "")
                self._usage_report_root_task_id = str(
                    getattr(job, "_usage_root_task_id", "") or "")
            self.updated_at = time.time()
            if job.kind in RUN_KINDS:
                self.phase = "done"
                self._update_resumable_run_locked(job)
            # Atomically pop this job's workspace lock token so THIS HTTP thread
            # releases the worker's lock right now (Job B can start immediately)
            # and the late-unwinding worker can never release it again -- nor
            # release a newer job's distinct token.
            lock_root = job.lock_root
            lock_owner = job.lock_owner
            job.lock_root = None
            job.lock_owner = None
        if stall_cleared:
            self.bus.publish("status")
        if subagents_settled:
            try:
                self.bus.publish(
                    "subagent", job=job.id,
                    subagents=[dict(x) for x in job.subagents])
            except Exception:
                pass
        if lock_owner is not None and lock_root is not None:
            try:
                workspace.release_lock(lock_root, owner=lock_owner)
            except Exception:
                pass
        internal_boot = job_is_internal_boot(job, self)
        self.cancel_waiters(reason or "Stopped by user")
        if not internal_boot:
            self._persist_session_status("stopped")
        self.add_message("system",
                         reason or "Stopped by user.",
                         kind="cancelled")
        self.bus.publish("job", job=job.id, state="end", kind=job.kind,
                         error=reason or "Stopped by user",
                         project_root=job.project_root,
                         terminal_status=job.terminal_status,
                         internal_boot=internal_boot)
        return True

    def attention_state(self) -> str:
        """The tab badge: what this session needs from the user right now.

        Reads attributes without `self.lock` so the registry can sum every
        tab without lock-ordering risk; each read is a single atomic load."""
        if self.pending_permission is not None or self._perm_slots:
            return "waiting_permission"
        rv = self.review
        if rv is not None and not rv.outcome and not rv.done.is_set():
            return "waiting_review"
        rq = self.review_queue
        if rq is not None:
            try:
                if rq.pending_reviews():
                    return "waiting_review"
            except Exception:
                pass
        if self.rate_limit:
            return "paused_rate_limit"
        job = self.job
        if job is not None and job.active:
            if job_is_internal_boot(job, self):
                return "idle"
            return "running"
        if self.last_job_terminal_status == "cancelled":
            return "cancelled"
        if self.last_job_error:
            return "failed"
        # W089: a nonzero Auto exit ends with `err == ""` but
        # `terminal_status == "failed"` -- the badge must still read failed.
        if self.last_job_terminal_status == "failed":
            return "failed"
        if self.last_job_done:
            return "done"
        return "idle"

    def live_session_status(self) -> str:
        """Live in-flight status for this tab's active session, or ``''`` when
        no job, modal, review, or rate-limit cooldown is active."""
        attn = self.attention_state()
        if attn in ("waiting_permission", "waiting_review", "paused_rate_limit"):
            return attn
        job = self.job
        if job is not None and job.active:
            if job_is_internal_boot(job, self):
                return ""
            try:
                subagents = list(job.subagents or ())
            except Exception:
                subagents = []
            for sa in subagents:
                if not isinstance(sa, dict):
                    continue
                sa_st = str(sa.get("status") or "").strip().lower()
                if sa_st in _ACTIVE_SUBAGENT_STATUSES or sa.get("ok") is None:
                    return "waiting_subagent"
            return "running"
        return ""

    # --- busy-session prompt queue ------------------------------------------

    def _queue_item_view(self, item: dict) -> dict:
        """A JSON-safe copy of one queued item, with the text redacted."""
        out = dict(item)
        out["text"] = _redact_queue_text(out.get("text", ""))
        out["pinned"] = list(out.get("pinned") or [])
        atts = out.get("attachments") or []
        out["attachments"] = [
            {
                "kind": str(a.get("kind") or "text"),
                "name": str(a.get("name") or ""),
                "mime": str(a.get("mime") or ""),
                "bytes": int(a.get("bytes") or len(str(a.get("text") or ""))),
            }
            for a in atts if isinstance(a, dict)
        ]
        out["creative"] = bool(out.get("creative", False))
        return out

    def _publish_queue(self) -> None:
        """Emit a redacted `queue_updated` SSE event after any queue mutation."""
        view = self.list_prompt_queue()
        with self.lock:
            n = len(self.prompt_queue)
        self.bus.publish("queue_updated", queue=view, queue_len=n)

    def enqueue_prompt(self, text, *, mode: str = "task",
                       pinned=None, attachments=None,
                       creative: bool = False) -> dict:
        """Append a follow-up prompt to this session's queue.

        Raises ``ValueError`` on empty text and ``QueueFullError`` at the
        ``MAX_QUEUED_PROMPTS`` cap. The returned item has redacted text (the
        raw intent stays in memory only).
        """
        text = str(text or "").strip()
        if not text:
            raise ValueError("A non-empty prompt is required.")
        item: dict[str, Any] = {
            "id": f"q_{uuid.uuid4().hex[:8]}",
            "text": text,
            "mode": str(mode or "task").strip().lower() or "task",
            "created_at": time.time(),
            "pinned": list(pinned or []),
            "attachments": [dict(a) for a in (attachments or [])
                            if isinstance(a, dict)],
            "creative": bool(creative),
        }
        with self.lock:
            if len(self.prompt_queue) >= MAX_QUEUED_PROMPTS:
                raise QueueFullError(
                    f"Queue is full ({MAX_QUEUED_PROMPTS} prompts).")
            self.prompt_queue.append(item)
        self._publish_queue()
        return self._queue_item_view(item)

    def edit_queued_prompt(self, item_id, text) -> dict | None:
        """Replace one queued item's text in place; None when it is gone."""
        text = str(text or "").strip()
        if not text:
            raise ValueError("A non-empty prompt is required.")
        with self.lock:
            for item in self.prompt_queue:
                if item.get("id") == item_id:
                    item["text"] = text
                    item.pop("held", None)
                    out = self._queue_item_view(item)
                    break
            else:
                return None
        self._publish_queue()
        return out

    def cancel_queued_prompt(self, item_id) -> bool:
        """Remove one queued item; True when it existed."""
        with self.lock:
            before = len(self.prompt_queue)
            self.prompt_queue[:] = [i for i in self.prompt_queue
                                    if i.get("id") != item_id]
            removed = len(self.prompt_queue) != before
        if removed:
            self._publish_queue()
        return removed

    def clear_prompt_queue(self) -> int:
        """Drop every queued prompt; returns how many were removed."""
        with self.lock:
            n = len(self.prompt_queue)
            self.prompt_queue.clear()
        if n:
            self._publish_queue()
        return n

    def reorder_prompt_queue(self, item_id, direction=None, *,
                             index=None, to_index=None, delta=None,
                             move=None) -> bool:
        """Move one queued prompt up/down or to an explicit 0-based index.

        Reordering only mutates the persisted queue list (and publishes the
        redacted `queue_updated` view); it never pops or executes an item.
        Returns True when the order changed.
        """
        with self.lock:
            n = len(self.prompt_queue)
            if n < 2 and index is None and to_index is None \
                    and not isinstance(direction, int):
                return False
            # Support an index-pair form reorder(from_index, to_index).
            if isinstance(item_id, int) and not isinstance(item_id, bool) \
                    and isinstance(direction, int) \
                    and not isinstance(direction, bool):
                from_i, target = item_id, direction
                if not (0 <= from_i < n):
                    return False
            else:
                from_i = None
                for i, item in enumerate(self.prompt_queue):
                    if item.get("id") == item_id \
                            or item.get("item_id") == item_id:
                        from_i = i
                        break
                if from_i is None:
                    return False
                target = None
                if direction is None and move is not None:
                    direction = move
                if to_index is not None:
                    target = to_index
                elif index is not None:
                    target = index
                elif delta is not None:
                    try:
                        target = from_i + int(delta)
                    except (TypeError, ValueError):
                        return False
                elif isinstance(direction, int) \
                        and not isinstance(direction, bool):
                    target = direction
                else:
                    word = str(direction or "").strip().lower()
                    if word in ("up", "move_up", "higher", "-1"):
                        target = from_i - 1
                    elif word in ("down", "move_down", "lower", "+1"):
                        target = from_i + 1
                    elif word in ("top", "first"):
                        target = 0
                    elif word in ("bottom", "last"):
                        target = n - 1
                    elif word == "":
                        return False
                    else:
                        try:
                            target = int(word)
                        except ValueError:
                            return False
            if not isinstance(target, int) or isinstance(target, bool):
                return False
            target = max(0, min(n - 1, target))
            if target == from_i:
                return False
            item = self.prompt_queue.pop(from_i)
            self.prompt_queue.insert(target, item)
        self._publish_queue()
        return True

    def list_prompt_queue(self) -> list[dict]:
        """The queue's redacted, JSON-safe view (oldest first)."""
        with self.lock:
            return [self._queue_item_view(item) for item in self.prompt_queue]

    def pop_next_prompt(self) -> dict | None:
        """Atomically pop the head of the queue (raw text), or None."""
        with self.lock:
            if not self.prompt_queue or self.prompt_queue[0].get("held"):
                return None
            item = self.prompt_queue.pop(0)
        self._publish_queue()
        return dict(item)

    def lease_wait_state(self):
        """The live ``ModelLeaseManager`` wait state for this session.

        ``None`` when the session is idle or holding a lease; otherwise a
        ``LeaseWaitInfo`` (callers convert it to ``.to_dict()`` or a falsy
        ``False``). Imported lazily so the GUI core never imports ``leases`` at
        startup.
        """
        try:
            from .. import leases as leases_mod
            return leases_mod.default_lease_manager().wait_state(self.session_id)
        except Exception:
            return None

    # --- engine telemetry ---------------------------------------------------------

    def note_llm_stream(self, f: dict) -> None:
        """Fold one throttled `llm_stream` delta into the active job's live
        drawer and push it to SSE listeners. The full snapshot also rides on
        /api/state, so a polling client and a late page load both see it."""
        d_reasoning = str(f.get("delta_reasoning") or "")
        d_content = str(f.get("delta_content") or "")
        try:
            tokens = int(f.get("tokens_so_far") or 0)
        except (TypeError, ValueError):
            tokens = 0
        try:
            speed = float(f.get("tok_per_sec") or 0.0)
        except (TypeError, ValueError):
            speed = 0.0
        phase = str(f.get("phase") or "")
        with self.lock:
            job = self.job if self.job is not None and self.job.active else None
            if job is None:
                return
            now = time.time()
            if d_reasoning:
                job.live_reasoning = (
                    job.live_reasoning + d_reasoning)[-MAX_LIVE_CHARS:]
                if not job.reasoning_started:
                    job.reasoning_started = now
                job.reasoning_text = (
                    job.reasoning_text + d_reasoning)[-MAX_LIVE_CHARS:]
                job.reasoning_elapsed_ms = max(
                    0, int((now - job.reasoning_started) * 1000))
            if d_content:
                job.live_content = (
                    job.live_content + d_content)[-MAX_LIVE_CHARS:]
            if phase:
                job.stream_phase = phase
            if tokens:
                job.live_tokens = tokens
            if speed:
                job.live_tok_per_sec = speed
            job.live_updated = now
            payload = {
                "job": job.id,
                "phase": job.stream_phase,
                "delta_reasoning": d_reasoning,
                "delta_content": d_content,
                "tokens": job.live_tokens,
                "tok_per_sec": round(job.live_tok_per_sec, 1),
                "reasoning_ms": job.reasoning_elapsed_ms,
                "reasoning_chars": len(job.reasoning_text),
                "updated": job.live_updated,
            }
        self.bus.publish("stream", **payload)

    def note_event(self, kind: str, f: dict) -> None:
        """Fold one harness event (the agent's EventLog listener) into the
        activity telemetry: the live phase and a recent tool-action feed.
        Only a phase change or a recorded action pings the page."""
        if kind in ("llm_start", "call", "subagent_start", "subagent_started",
                    "subagent_step", "subagent_finished", "subagent_failed"):
            try:
                from . import jobs as _jobs_mod
                _jobs_mod.update_live_telemetry_event(self, kind, f)
                if kind in ("llm_start", "call"):
                    _jobs_mod.publish_live_telemetry(self)
            except Exception:
                pass
        if kind == "llm_stream":
            self.note_llm_stream(f)
            return
        if kind == "llm_start":
            # Heartbeat on: a request just left for the model. The page's
            # timer ticks from `started` until the matching `call` lands.
            with self.lock:
                self.llm_call = {
                    "provider": str(f.get("provider") or ""),
                    "model": str(f.get("model") or ""),
                    "phase": str(f.get("phase") or ""),
                    "started": time.time()}
                job = (self.job if self.job is not None and self.job.active
                       else None)
                if job is not None:
                    # Each request gets a fresh drawer buffer; the previous
                    # call's reasoning/output is already in the transcript.
                    job.live_reasoning = ""
                    job.live_content = ""
                    job.live_tokens = 0
                    job.live_tok_per_sec = 0.0
                    job.stream_phase = ""
                    job.live_updated = time.time()
                    # WP-9704: the stall clock starts when an LLM HTTP call is
                    # actually in flight, never from job creation.
                    job.stall_reset_at = job.live_updated
            self.bus.publish("status")
            return
        if kind == "call":
            with self.lock:
                self.llm_call = {}
            self.bus.publish("status")
            return
        if kind in ("interleaved_turn", "tool_call", "tool_result",
                    "edit_staged", "gate_error", "finish", "task_finish"):
            self._note_interleaved(kind, f)
            return
        if kind in ("tool_start", "tool_done"):
            self._record_tool_timeline(kind, f)
            return
        if kind in ("subagent_start", "subagent_started", "subagent_step",
                    "subagent_finished", "subagent_failed",
                    "subagent_evidence"):
            self._record_subagent_event(kind, f)
            return
        action = None
        step_n = None
        if kind == "step":
            action = {"tool": str(f.get("action") or "step"),
                      "detail": str(f.get("detail") or "")[:120],
                      "ok": not f.get("error")}
            step_n = f.get("n")
            self._record_tool_timeline("step", f)
        elif kind == "incremental_edit":
            tail = "" if f.get("ok") else \
                " -- " + str(f.get("reason") or "")[:80]
            action = {"tool": "edit-hunk",
                      "detail": f"{f.get('target', '?')}/{f.get('of', '?')}"
                                + tail,
                      "ok": bool(f.get("ok"))}
        elif kind == "edit_intents":
            action = {"tool": "edit-intents",
                      "detail": ", ".join(str(x)
                                          for x in (f.get("files") or []))[:120],
                      "ok": True}
        elif kind == "pinned_context":
            action = {"tool": "pinned-context",
                      "detail": str(f.get("summary") or "")[:120],
                      "ok": True}
        elif kind == "verify":
            action = {"tool": "verify",
                      "detail": f"round {f.get('round', '?')}: "
                                f"{f.get('errors', 0)} error(s), "
                                f"{f.get('warnings', 0)} warning(s)",
                      "ok": not f.get("errors")}
        elif kind == "tests":
            action = {"tool": "tests",
                      "detail": "passed" if f.get("ok") else "failed",
                      "ok": bool(f.get("ok"))}
        elif kind == "specialist_routed":
            action = {"tool": "specialist",
                      "detail": f"{f.get('profile', '?')} "
                                f"({f.get('model', '?')}) <- "
                                f"{f.get('specialty', '?')}",
                      "ok": True}
        elif kind == "model_swap":
            action = {"tool": "model-swap",
                      "detail": f"{f.get('unloaded') or '-'} -> "
                                f"{f.get('loaded', '?')} "
                                f"({f.get('elapsed_s', 0)}s)",
                      "ok": True}
        ping = kind in EVENT_PHASE or action is not None
        with self.lock:
            if kind == "fold":
                self.folds += 1
            if kind in EVENT_PHASE:
                self.phase = EVENT_PHASE[kind]
            if step_n is not None:
                try:
                    self.gather_steps = max(self.gather_steps, int(step_n))
                except (TypeError, ValueError):
                    pass
            if action is not None:
                self.actions.append(action)
            if kind == "specialist_routed":
                self.specialist = {
                    "profile": str(f.get("profile") or ""),
                    "model": str(f.get("model") or ""),
                    "specialty": str(f.get("specialty") or "")}
            elif kind == "model_swap" and self.cfg is not None \
                    and str(f.get("loaded") or "") == str(self.cfg.model or ""):
                self.specialist = {}   # the worker got its card back
        if ping:
            self.bus.publish("status")

    @staticmethod
    def _brief_tool_args(args: Any) -> str:
        if not args:
            return ""
        if isinstance(args, str):
            return safety.redact(args)[:200]
        if isinstance(args, dict):
            parts = []
            for k in ("file", "path", "rel", "command", "cmd", "pattern",
                      "symbol", "query", "url", "task", "name"):
                v = args.get(k)
                if v not in (None, ""):
                    parts.append(f"{k}={str(v)[:100]}")
            if not parts:
                for k, v in list(args.items())[:3]:
                    if v not in (None, ""):
                        parts.append(f"{k}={str(v)[:60]}")
            return safety.redact(" ".join(parts))[:200]
        return safety.redact(str(args))[:200]

    def _record_tool_timeline(self, kind: str, f: dict) -> None:
        """Append or update one live tool-call timeline card on the active Job
        and broadcast it over SSE (`tool_timeline`) for inline chat cards."""
        now = time.time()
        card_out = None
        job_id = 0
        with self.lock:
            job = self.job if self.job is not None and self.job.active else None
            if job is None:
                return
            job_id = job.id
            tl = job.tool_timeline
            if kind in ("tool_start", "tool_call"):
                cid = str(f.get("id") or f"tc-{len(tl) + 1}")
                tool_name = str(f.get("tool") or f.get("name") or "tool")
                args_preview = str(f.get("args_preview") or "")
                if not args_preview:
                    args_preview = self._brief_tool_args(f.get("args"))
                else:
                    args_preview = safety.redact(args_preview)[:200]
                entry = {
                    "id": cid,
                    "tool": tool_name,
                    "args_preview": args_preview,
                    "output_preview": "",
                    "status": "running",
                    "ok": None,
                    "duration_ms": 0,
                    "exit_code": None,
                    "chars": 0,
                    "started_at": now,
                }
                tl.append(entry)
                if len(tl) > 80:
                    del tl[:-80]
                card_out = dict(entry)
            elif kind in ("tool_done", "tool_result"):
                cid = str(f.get("id") or "")
                tool_name = str(f.get("tool") or f.get("name") or "tool")
                ok = bool(f.get("ok", True))
                preview = safety.redact(
                    str(f.get("output_preview") or f.get("preview") or "")
                )[:2000]
                dur = f.get("duration_ms")
                exit_code = f.get("exit_code")
                chars = int(f.get("chars") or len(preview))
                matched = None
                if cid:
                    for item in reversed(tl):
                        if item.get("id") == cid:
                            matched = item
                            break
                if matched is None:
                    matched = {
                        "id": cid or f"tc-{len(tl) + 1}",
                        "tool": tool_name,
                        "args_preview": safety.redact(
                            str(f.get("args_preview") or ""))[:200],
                        "started_at": now,
                    }
                    tl.append(matched)
                    if len(tl) > 80:
                        del tl[:-80]
                if dur is None:
                    dur = max(0, int((now - float(matched.get("started_at") or now)) * 1000))
                matched["status"] = "ok" if ok else "error"
                matched["ok"] = ok
                matched["output_preview"] = preview
                matched["duration_ms"] = int(dur or 0)
                if exit_code is not None:
                    matched["exit_code"] = exit_code
                matched["chars"] = chars
                card_out = dict(matched)
            elif kind == "step":
                action = str(f.get("action") or "").strip()
                if not action:
                    return
                n = f.get("n", len(tl) + 1)
                cid = f"step-{n}"
                ok = not f.get("error")
                preview = safety.redact(
                    str(f.get("output_preview") or f.get("preview") or "")
                )[:2000]
                entry = {
                    "id": cid,
                    "tool": action,
                    "args_preview": safety.redact(
                        str(f.get("detail") or ""))[:200],
                    "output_preview": preview,
                    "status": "ok" if ok else "error",
                    "ok": ok,
                    "duration_ms": int(f.get("duration_ms") or 0),
                    "exit_code": f.get("exit_code"),
                    "chars": int(f.get("obs_chars") or len(preview)),
                    "started_at": now,
                }
                tl.append(entry)
                if len(tl) > 80:
                    del tl[:-80]
                card_out = dict(entry)
        if card_out is not None:
            self.bus.publish("tool_timeline", job=job_id, item=card_out)

    def _record_subagent_event(self, kind: str, f: dict) -> None:
        """Track active/completed subagent cards on the active Job for F-11.

        WP-91103A: each card carries the parent linkage (`parent_session_id`,
        `child_id`), the worktree branch and the live activity the UI needs for
        a nested card (activity label, turn count, tokens, cost). A child is
        NEVER promoted to a top-level GUI tab: it lives inside its parent's
        `job.subagents` list only.
        """
        now = time.time()
        job_id = 0
        snapshot = None
        with self.lock:
            job = self.job if self.job is not None and self.job.active else None
            if job is None:
                return
            job_id = job.id
            cid = str(f.get("child_id") or "").strip()
            sid = str(f.get("session_id") or cid or f.get("id")
                      or f"sub-{len(job.subagents) + 1}")
            role = str(f.get("role") or "subagent")
            matched = None
            for item in job.subagents:
                if item.get("session_id") == sid \
                        or (cid and item.get("child_id") == cid):
                    matched = item
                    break
            if matched is None:
                matched = {
                    "session_id": sid,
                    "role": role,
                    "task": safety.redact(str(
                        f.get("task") or f.get("brief") or ""))[:200],
                    "profile": str(f.get("profile") or ""),
                    "model": str(f.get("model") or ""),
                    "thinking_level": str(f.get("thinking_level") or ""),
                    "thinking_effective": str(f.get("thinking_effective") or ""),
                    "status": "running",
                    "ok": None,
                    "error": "",
                    "started_at": now,
                    "child_id": cid,
                    "parent_session_id": str(
                        f.get("parent_session_id") or self.session_id or ""),
                    "branch": str(f.get("worktree_branch")
                                  or f.get("branch") or ""),
                    "turns": 0,
                    "activity": "",
                    "updated_at": now,
                    "tokens": 0,
                    "cost_usd": 0.0,
                }
                job.subagents.append(matched)
                if len(job.subagents) > 32:
                    del job.subagents[:-32]
            if cid:
                matched["child_id"] = cid
            for key in ("role", "profile", "model",
                        "thinking_level", "thinking_effective"):
                val = str(f.get(key) or "").strip()
                if val:
                    matched[key] = val
            branch = str(f.get("worktree_branch") or f.get("branch")
                         or "").strip()
            if branch:
                matched["branch"] = branch
            parent = str(f.get("parent_session_id") or "").strip()
            if parent:
                matched["parent_session_id"] = parent
            try:
                total = int(f.get("tokens") or 0)
                if not total:
                    total = int(f.get("tokens_in") or 0) \
                        + int(f.get("tokens_out") or 0)
                if total:
                    matched["tokens"] = max(int(matched.get("tokens") or 0),
                                            total)
                cost = float(f.get("cost_usd") or 0.0)
                if cost:
                    matched["cost_usd"] = max(
                        float(matched.get("cost_usd") or 0.0), cost)
            except (TypeError, ValueError):
                pass
            if kind == "subagent_step":
                try:
                    matched["turns"] = max(int(matched.get("turns") or 0),
                                           int(f.get("step_index") or 0))
                except (TypeError, ValueError):
                    pass
                act = str(f.get("action") or "").strip()
                summ = str(f.get("summary") or "").strip()
                label = (act + (" " + summ if summ else "")).strip() or "step"
                matched["activity"] = safety.redact(label)[:120]
                matched["updated_at"] = now
            if kind in ("subagent_finished", "subagent_failed"):
                status = normalize_subagent_status(kind, f)
                matched["status"] = status
                matched["ok"] = status == "done"
                matched["activity"] = ""
                if status != "done":
                    err = str(f.get("error") or "").strip()
                    if not err:
                        err = {"cancelled": "cancelled",
                               "interrupted": "interrupted"}.get(status,
                                                                 "failed")
                    matched["error"] = safety.redact(err)[:300]
                else:
                    matched["error"] = ""
                matched["updated_at"] = now
            elif kind in ("subagent_start", "subagent_started"):
                status = normalize_subagent_status(kind, f)
                if str(matched.get("status") or "").lower() in \
                        SUBAGENT_TERMINAL_STATUSES or status != "running":
                    # A retry on the same card starts a fresh attempt: never
                    # inherit the previous attempt's terminal verdict.
                    matched["started_at"] = now
                    matched["turns"] = 0
                    matched["activity"] = ""
                    matched["error"] = ""
                    matched["ok"] = None
                matched["status"] = status
                matched["updated_at"] = now
            snapshot = [dict(x) for x in job.subagents]
        if snapshot is not None:
            self.bus.publish("subagent", job=job_id, subagents=snapshot)

    @staticmethod
    def _reconcile_subagents_locked(job: Job, status: str = "interrupted",
                                    error: str = "") -> bool:
        """Force every still-active subagent card of `job` to a terminal
        verdict. Caller holds ``self.lock``; True when something changed.

        WP-91103A: an interrupted/ended parent run must never leave a nested
        card stuck on "running" with a live Cancel action.
        """
        changed = False
        now = time.time()
        reason = safety.redact(str(error or status or "interrupted"))[:300]
        for item in list(getattr(job, "subagents", ()) or ()):
            if not isinstance(item, dict):
                continue
            current = str(item.get("status") or "").strip().lower()
            if current in SUBAGENT_TERMINAL_STATUSES:
                continue
            item["status"] = status if status in SUBAGENT_TERMINAL_STATUSES \
                else "interrupted"
            item["ok"] = False
            if not str(item.get("error") or "").strip():
                item["error"] = reason
            item["activity"] = ""
            item["updated_at"] = now
            changed = True
        return changed

    def _note_interleaved(self, kind: str, f: dict) -> None:
        """One interleaved-engine event: keep a bounded feed for the Activity
        pane's live tool-call cards and push it to SSE listeners. The phase
        follows EVENT_PHASE like every other harness event; the /api/state
        poll stays authoritative after a reconnect."""
        rec: dict = {"kind": kind, "t": time.time(), "turn": f.get("turn", 0)}
        if kind == "interleaved_turn":
            rec.update(calls=[str(c) for c in (f.get("calls") or [])[:12]],
                       tokens=int(f.get("tokens") or 0),
                       mode=str(f.get("mode") or ""),
                       text=bool(f.get("text")),
                       note=str(f.get("note") or "")[:200])
        elif kind == "tool_call":
            rec.update(name=str(f.get("name") or ""),
                       id=str(f.get("id") or ""),
                       args=f.get("args") or {})
        elif kind == "tool_result":
            rec.update(name=str(f.get("name") or ""),
                       id=str(f.get("id") or ""),
                       ok=bool(f.get("ok")),
                       chars=int(f.get("chars") or 0),
                       preview=str(f.get("preview") or "")[:400],
                       novel=bool(f.get("novel")),
                       gate_errors=int(f.get("gate_errors") or 0))
        elif kind == "edit_staged":
            rec.update(file=str(f.get("file") or ""),
                       added=int(f.get("added") or 0),
                       removed=int(f.get("removed") or 0),
                       applied=bool(f.get("applied")),
                       deleted=bool(f.get("deleted")),
                       fuzzy=bool(f.get("fuzzy")),
                       message=str(f.get("message") or "")[:200],
                       diff=str(f.get("diff") or "")[:4000])
        elif kind == "gate_error":
            rec.update(file=str(f.get("file") or ""),
                       gate=str(f.get("gate") or ""),
                       message=str(f.get("message") or "")[:300],
                       rolled_back=bool(f.get("rolled_back")))
        elif kind in ("finish", "task_finish"):
            rec.update(ok=bool(f.get("ok")),
                       stop_reason=str(f.get("stop_reason") or ""),
                       summary=str(f.get("summary") or "")[:600],
                       changed_files=[str(x) for x in
                                      (f.get("changed_files") or [])[:30]],
                       turns=int(f.get("turns") or 0),
                       tool_calls=int(f.get("tool_calls") or 0),
                       applied=bool(f.get("applied")),
                       error=str(f.get("error") or "")[:300])
        with self.lock:
            self.interleaved.append(rec)
            if kind in EVENT_PHASE:
                self.phase = EVENT_PHASE[kind]
        if kind in ("tool_call", "tool_result"):
            self._record_tool_timeline(kind, f)
        self.bus.publish("interleaved", **rec)
        self.bus.publish("status")

    # --- auto-update notice & upgrade run (pedacito.update) ---------------------

    def note_update(self, info: dict | None) -> None:
        """Publish the startup/manual check's result; the banner renders from
        `status().update`. A disabled or offline check simply clears it."""
        with self.lock:
            self.update = dict(info) if info else None
            payload = dict(self.update) if self.update else None
        self.bus.publish("update", update=payload)

    def note_startup_update(self, info: dict | None) -> None:
        """The startup daemon's callback. The check began before any project
        was open (cfg=None), so it passed the global opt-out gate; a project
        opened since may opt out, and open_project already cleared the
        banner. A late result must not re-show it there."""
        if info and not update_mod.updates_enabled(self.cfg):
            info = None
        self.note_update(info)

    def update_run_start(self, command: list[str]) -> threading.Event:
        cancel = threading.Event()
        with self.lock:
            self.update_cancel = cancel
            self.update_run = {"running": True, "ok": None, "code": None,
                               "output": "", "command": list(command),
                               "detail": "", "cancelling": False}
            payload = dict(self.update_run)
        self.bus.publish("update_run", **payload)
        return cancel

    def cancel_update_run(self) -> bool:
        """Ask the running upgrade worker to stop. False when idle, so the
        route can answer 409 without pretending a cancel happened."""
        with self.lock:
            if not self.update_run.get("running") or self.update_cancel is None:
                return False
            event = self.update_cancel
            self.update_run["cancelling"] = True
            payload = dict(self.update_run)
        event.set()
        self.bus.publish("update_run", **payload)
        return True

    def note_update_output(self, line: str) -> None:
        """One subprocess line into the upgrade drawer (capped tail buffer)."""
        with self.lock:
            out = self.update_run["output"] + line + "\n"
            if len(out) > MAX_UPDATE_OUTPUT:
                out = out[-MAX_UPDATE_OUTPUT:]
            self.update_run["output"] = out
        self.bus.publish("update_output", line=line)

    def update_run_done(self, code: int, detail: str = "") -> None:
        with self.lock:
            self.update_cancel = None
            self.update_run["running"] = False
            self.update_run["code"] = code
            self.update_run["ok"] = code == 0
            self.update_run["detail"] = detail
            self.update_run["cancelling"] = False
            payload = dict(self.update_run)
        self.bus.publish("update_run", **payload)

    def engine(self, *, lite: bool = False) -> dict:
        """Engine V2 state for the ACTIVITY & PLAN panel: the live phase,
        step/call counters, read spans in the ledger, the requirement ledger,
        and the recent gather/microloop actions. The shared agent is read
        best-effort: its per-run attributes survive the run, so the ledger
        keeps showing what the last GUI-driven task/explain run touched."""
        with self.lock:
            agent, client = self._agent, self.client
            job = self.job if self.job is not None and self.job.active else None
            actions = [dict(a) for a in self.actions][-12:]
            raw_interleaved = (list(self.interleaved)[-16:] if lite
                               else list(self.interleaved)[-40:])
            steps = self.gather_steps
            specialist = dict(self.specialist)
            stats = dict(getattr(client, "stats", None) or {}) if client is not None else {}
            if job is None:
                phase = self.phase or "idle"
            else:
                phase = self.phase or (
                    "gather" if job.kind in RUN_KINDS else "idle")
                site = str(getattr(client, "site", "") or "") if client else ""
                phase = SITE_PHASE.get(site, phase)
        if lite:
            interleaved = []
            for r in raw_interleaved:
                item = dict(r)
                if isinstance(item.get("diff"), str) and len(item["diff"]) > 600:
                    item["diff"] = item["diff"][:600]
                if isinstance(item.get("preview"), str) and len(item["preview"]) > 240:
                    item["preview"] = item["preview"][:240]
                if isinstance(item.get("summary"), str) and len(item["summary"]) > 240:
                    item["summary"] = item["summary"][:240]
                interleaved.append(item)
        else:
            interleaved = [dict(r) for r in raw_interleaved]
        read_spans = 0
        requirements: list[dict] = []
        try:
            ledger = getattr(agent, "_read_spans", None) or {}
            read_spans = sum(len(v) for v in ledger.values())
        except (TypeError, AttributeError, RuntimeError):
            pass
        try:
            tracker = getattr(agent, "requirements", None)
            for req in list(getattr(tracker, "items", None) or []):
                requirements.append({
                    "text": str(req.text)[:90],
                    "state": str(req.state),
                    "kind": str(req.kind),
                    "reads": len(req.read_spans),
                    "edits": len(req.edit_spans),
                    "anchors": len(req.anchors),
                })
        except (TypeError, AttributeError):
            pass
        return {"phase": phase, "steps": steps, "calls": stats.get("calls", 0),
                "read_spans": read_spans,
                "requirements": requirements[:8], "actions": actions,
                "specialist": specialist, "interleaved": interleaved}

    # --- live permission broker ----------------------------------------------

    def _refresh_pending_locked(self) -> None:
        """`pending_permission` mirrors the oldest unanswered request (the
        modal). Caller holds `self.lock`."""
        if not self._perm_slots:
            self.pending_permission = None
            return
        oldest = min(self._perm_slots.values(),
                     key=lambda s: s["req"]["created_at"])
        self.pending_permission = dict(oldest["req"])

    def notify_gui(self, payload: dict) -> None:
        """The GUI notification sink: a redacted `notify` event for the page."""
        self.bus.publish("notify", **payload)

    def _notify_permission(self, req: dict) -> None:
        try:
            from .. import notify as notify_mod
            root = str(getattr(self, "root", "") or "")
            note = notify_mod.make_notification(
                "permission",
                str(req.get("action_summary") or req.get("reason") or ""),
                session_id=self.session_id,
                project=Path(root).name if root else "")
            notify_mod.dispatch_async(self.cfg, note, gui_sink=self.notify_gui)
        except _GUI_CORE_ERRORS as exc:
            logger.debug("Could not dispatch completed-job notification: %s", exc)
            pass

    def _record_local_service_ports(self, ports) -> None:
        with self.lock:
            for port in (ports or ()):
                if (isinstance(port, int) and not isinstance(port, bool)
                        and 1 <= port <= 65535):
                    self.local_service_ports.add(port)

    def active_local_service_ports(self) -> tuple[int, ...]:
        with self.lock:
            return tuple(sorted(self.local_service_ports))

    def active_external_write_roots(self) -> tuple[Path, ...]:
        out: dict[str, Path] = {}
        with self.lock:
            grants = list(self.run_allow) + list(self.session_allow)
        for cat, k in grants:
            if cat != security.CAT_EXTERNAL_WRITE:
                continue
            text = str(k or "").strip()
            if not text:
                continue
            try:
                p = Path(text)
                if not p.is_absolute():
                    continue
                if security.is_external_always_allow_blocked(p)[0]:
                    continue
                resolved = p.resolve()
                out[resolved.as_posix()] = resolved
            except (OSError, ValueError):
                continue
        return tuple(sorted(out.values(), key=lambda p: p.as_posix()))

    # --- External Roots & Grants Manager (F-09) ----------------------------

    def external_roots_and_grants(self) -> dict:
        """Configured `allowed_read_roots`/`allowed_write_roots` plus the live
        session/project broker grants, for the Security view (F-09)."""
        with self.lock:
            cfg = self.cfg
            root = self.root
            session_allow = sorted(self.session_allow)
            run_allow = sorted(self.run_allow)
        if cfg is None:
            cfg = self.global_config()
        read_roots = [str(r) for r in (getattr(cfg, "allowed_read_roots", ()) or ())]
        write_roots = [str(r) for r in (getattr(cfg, "allowed_write_roots", ()) or ())]
        grants: list[dict] = []
        session_set = set(session_allow)
        for cat, key in sorted(set(session_allow) | set(run_allow)):
            grants.append({
                "category": cat,
                "key": key,
                "scope": "session" if (cat, key) in session_set else "run",
                "label": security.CATEGORY_LABELS.get(cat, cat),
            })
        return {
            "allowed_read_roots": read_roots,
            "allowed_write_roots": write_roots,
            "grants": grants,
            "project_root": str(root) if root is not None else "",
        }

    @_isolation.owner_action
    def add_external_root(self, kind: str, value: str) -> tuple[bool, str]:
        """Append `value` to `allowed_read_roots`/`allowed_write_roots` and
        persist it strictly to the USER config (never the repo config)."""
        kind = str(kind or "").strip().lower()
        if kind not in ("read", "write"):
            return False, "kind must be 'read' or 'write'"
        value = str(value or "").strip()
        if not value:
            return False, "give a folder path"
        try:
            raw_path = Path(value).expanduser()
            if not raw_path.is_absolute():
                return False, (
                    f"the path must be absolute (got {value!r}); "
                    "choose an absolute folder path")
            resolved = raw_path.resolve()
        except (OSError, ValueError):
            return False, f"cannot resolve path: {value}"
        if not resolved.is_absolute():
            return False, "the path must be absolute"
        # H5-33: hard-refuse host-denylisted, overly broad, or sensitive paths
        # (including symlinks resolving into them and `/etc` / `/root`) BEFORE
        # persisting to user config.
        for candidate in (raw_path, resolved):
            blocked, reason = security.is_host_denylisted(candidate)
            if blocked:
                return False, f"Refusing denylisted host path '{resolved}': {reason}"
            if security.is_overly_broad_root(candidate):
                return False, f"Refusing overly broad root '{resolved}'"
            if security.is_sensitive_path(candidate):
                return False, f"Refusing sensitive/credential path '{resolved}'"
        if resolved.as_posix().rstrip("/") in ("/etc", "/private/etc", "/root", "/var/root"):
            return False, f"Refusing protected system directory '{resolved}'"
        key = "allowed_read_roots" if kind == "read" else "allowed_write_roots"
        with self.lock:
            cfg = self.cfg
        if cfg is None:
            cfg = self.global_config()
        current = list(getattr(cfg, key, ()) or ())
        entry = resolved.as_posix()
        if entry in current:
            return True, ""
        new_list = current + [entry]
        try:
            from . import settings_api
            settings_api.apply_changes("user", None, {key: new_list}, [])
        except Exception as exc:
            logger.debug("Could not persist %s: %s", key, exc)
            return False, str(exc)
        with self.lock:
            if self.cfg is not None:
                setattr(self.cfg, key, tuple(new_list))
            if self._global_cfg is not None:
                setattr(self._global_cfg, key, tuple(new_list))
            self._global_cfg_stamp = None
        self.bus.publish("status")
        return True, ""

    @_isolation.owner_action
    def revoke_external_grant(self, kind: str, value: str, *,
                              category: str = "", key: str = "") -> tuple[bool, str]:
        """Remove one entry: a configured root (read/write) or a live grant."""
        kind = str(kind or "").strip().lower()
        value = str(value or "")
        if kind == "grant":
            cat = str(category or "")
            k = str(key or "")
            with self.lock:
                self.run_allow.discard((cat, k))
                self.session_allow.discard((cat, k))
            self.bus.publish("status")
            return True, ""
        if kind in ("read", "write"):
            key_name = "allowed_read_roots" if kind == "read" else "allowed_write_roots"
            with self.lock:
                cfg = self.cfg
            if cfg is None:
                cfg = self.global_config()
            current = list(getattr(cfg, key_name, ()) or ())
            new_list = [r for r in current if str(r).rstrip("/") != value.rstrip("/")]
            if len(new_list) == len(current):
                return True, ""
            try:
                from . import settings_api
                settings_api.apply_changes("user", None, {key_name: new_list}, [])
            except Exception as exc:
                logger.debug("Could not persist %s: %s", key_name, exc)
                return False, str(exc)
            with self.lock:
                if self.cfg is not None:
                    setattr(self.cfg, key_name, tuple(new_list))
                if self._global_cfg is not None:
                    setattr(self._global_cfg, key_name, tuple(new_list))
                self._global_cfg_stamp = None
            self.bus.publish("status")
            return True, ""
        return False, f"unknown kind: {kind}"

    def clear_plan_state(self) -> None:
        """Clear the active plan path and cached plan issues (U-05)."""
        with self.lock:
            self.plan_path = None
            self.plan_issues = []


    def clear_run_grants(self) -> None:
        """W074: clear run-scoped (`allow_run`) grants at run end / pause / resume."""
        with self.lock:
            self.run_allow.clear()

    def has_workspace_write_grant(self, root=None) -> bool:
        """True when this session holds an in-workspace write grant."""
        del root
        sentinel = (security.CAT_MODE_ESCALATION,
                    security.WORKSPACE_WRITE_SENTINEL)
        with self.lock:
            grants = list(self.run_allow) + list(self.session_allow)
        for cat, key in grants:
            if (cat, key) == sentinel:
                return True
            if cat == security.CAT_MODE_ESCALATION and str(key).startswith(
                    "mode_escalation:allow_write"):
                return True
        return False

    def has_sandbox_workspace_shell_grant(self, root=None) -> bool:
        """True when this session holds a sandboxed workspace-shell grant."""
        del root
        with self.lock:
            grants = list(self.run_allow) + list(self.session_allow)
        sentinel = security.SANDBOX_WORKSPACE_SHELL_SENTINEL
        for cat, key in grants:
            if cat in (security.CAT_SHELL, security.CAT_TEST_EXECUTION) \
                    and str(key) == sentinel:
                return True
        return False

    def _grant_live_allow_write(self) -> None:
        """Set allow_write=True on live/current-session config in memory only."""
        with self.lock:
            targets: list[object] = []
            if self.cfg is not None:
                targets.append(self.cfg)
            agent = self._agent  # raw read: do not trigger lazy index under lock
            agent_cfg = getattr(agent, "cfg", None) if agent is not None else None
            if agent_cfg is not None:
                targets.append(agent_cfg)
            try:
                sess = session_ctx.current_session()
                sess_cfg = getattr(sess, "cfg", None) if sess is not None else None
                if sess_cfg is not None:
                    targets.append(sess_cfg)
            except Exception:
                pass
            seen: set[int] = set()
            tracked = {id(cfg) for cfg, _orig in self._transient_allow_write_cfgs}
            for cfg in targets:
                if cfg is None or id(cfg) in seen:
                    continue
                seen.add(id(cfg))
                if not hasattr(cfg, "allow_write"):
                    continue
                if id(cfg) not in tracked:
                    try:
                        orig = bool(getattr(cfg, "allow_write", False))
                    except Exception:
                        orig = False
                    self._transient_allow_write_cfgs.append((cfg, orig))
                    tracked.add(id(cfg))
                try:
                    if not getattr(cfg, "allow_write", False):
                        setattr(cfg, "allow_write", True)
                except Exception:
                    pass

    def _restore_transient_allow_write_locked(self) -> None:
        entries = list(self._transient_allow_write_cfgs)
        self._transient_allow_write_cfgs.clear()
        for cfg, orig in entries:
            try:
                if not orig and getattr(cfg, "allow_write", False):
                    setattr(cfg, "allow_write", False)
            except Exception:
                pass

    def reset_session_grants(self) -> None:
        """Explicit session-clear helper: drop all session-scoped grants.

        Called only on a real session clear (project switch / new thread /
        policy change), never between Auto steps or subagent calls.
        """
        with self.lock:
            self.session_allow.clear()
            self.local_service_ports.clear()
            self._restore_transient_allow_write_locked()

    def clear_session_grants(self) -> None:
        """W074: expire all run- and session-scoped grants when policy changes."""
        with self.lock:
            self.run_allow.clear()
            self.reset_session_grants()

    def revalidate_policy_grants(self, cfg=None, root=None) -> bool:
        """W074: recompute policy fingerprint and expire session grants on change.

        Returns True when the policy fingerprint changed and grants were cleared.
        """
        from .. import policy as policy_mod
        with self.lock:
            eff_cfg = cfg if cfg is not None else self.cfg
            eff_root = root if root is not None else self.root
        if eff_cfg is None:
            try:
                eff_cfg = self.global_config()
            except Exception:
                eff_cfg = None
        fp = policy_mod.policy_fingerprint(eff_cfg, eff_root)
        changed = False
        with self.lock:
            if self._policy_fingerprint is None:
                self._policy_fingerprint = fp
            elif fp != self._policy_fingerprint:
                self._policy_fingerprint = fp
                self.run_allow.clear()
                self.reset_session_grants()
                changed = True
        return changed

    def request_permission(self, info: dict) -> tuple[bool, str]:
        """The broker hook (installed into `pedacito.security`). Blocks the
        calling worker thread until the user answers the GUI modal.

        Order of checks: policy revalidation, "Allow for Run"/"Allow for
        Session" cache, then the live request to the browser (timeout
        `PERMISSION_TIMEOUT`, interruptible by Stop).
        Returns `(allowed, message for the model)`."""
        category = str(info.get("category") or "")
        raw_key = str(info.get("key") or info.get("detail") or "")
        setting_key = str(info.get("setting_key") or "")
        project_root = str(info.get("project_root") or "")
        with self.lock:
            fallback_root = str(self.root or "")
        scope_root = project_root or fallback_root
        shell_cmd = str(info.get("detail") or raw_key or "")
        if category == security.CAT_MODE_ESCALATION:
            key = security._broker_key(security.mode_escalation_scope_key(
                raw_key, setting_key, scope_root))
        else:
            key = raw_key
        # GUI-05: raise the silent 4,000-char diff clip so the modal's
        # expandable line-numbered toggle has the full diff to show.
        diff_preview = str(info.get("diff_preview") or "")[:40_000]
        target_path = str(info.get("target_path") or "")
        always_allow_blocked = bool(info.get("always_allow_blocked"))
        always_allow_block_reason = str(
            info.get("always_allow_block_reason") or "")
        service_cli = str(info.get("service_cli") or "")
        _raw_ports = info.get("service_ports")
        if isinstance(_raw_ports, int):
            _raw_ports = (_raw_ports,)
        service_ports = tuple(
            int(p) for p in (_raw_ports or ())
            if isinstance(p, int) and not isinstance(p, bool)
            and 1 <= int(p) <= 65535
        )
        # WP-9906B: brokered external move/delete payload forwarding so the
        # two-step GUI gate can render exact canonical targets, item count,
        # total size and the hard-denylist refusal markers.
        ext_broker = category in ("external_move", "external_delete")
        ext_targets = info.get("targets")
        if not isinstance(ext_targets, (list, tuple)):
            ext_targets = ()
        ext_canonical = info.get("canonical_paths")
        if not isinstance(ext_canonical, (list, tuple)):
            ext_canonical = ()
        # W074: revalidate policy & expire session grants before checking cache.
        self.revalidate_policy_grants(root=project_root or None)
        with self.lock:
            eff_cfg = self.cfg
            eff_root = project_root or self.root
        if eff_cfg is None:
            try:
                eff_cfg = self.global_config()
            except Exception:
                eff_cfg = None
        try:
            from .. import policy as policy_mod
            if policy_mod.policy_active(eff_cfg, eff_root):
                pol = policy_mod.PolicyEngine(eff_cfg, root=eff_root)
                if pol.approval_policy == "never" or pol.schema_errors:
                    self.bus.publish("status")
                    return False, security.DENIED_MESSAGE
        except Exception:
            return False, security.DENIED_MESSAGE

        with self.lock:
            if ext_broker:
                # WP-9906B: strictly one-shot — cached run/session grants are
                # never honoured for external move/delete (and are never
                # created for these categories in the first place).
                pass
            elif category == security.CAT_EXTERNAL_WRITE:
                check_target = target_path or key
                if not _taint_quarantined("external_write", check_target):
                    if (not always_allow_blocked
                            and ((category, key) in self.run_allow
                                 or (category, key) in self.session_allow
                                 or _external_write_covered(
                                     self.run_allow, self.session_allow,
                                     check_target))):
                        return True, ""
            elif category == security.CAT_LOCAL_SERVICE:
                if ((category, key) in self.run_allow
                        or (category, key) in self.session_allow):
                    if not _taint_quarantined("local_service", key):
                        self._record_local_service_ports(service_ports)
                        return True, ""
            else:
                if category == security.CAT_MODE_ESCALATION and \
                        _workspace_write_covered(
                            self.run_allow, self.session_allow, info,
                            scope_root):
                    cap = security._CATEGORY_CAPABILITY.get(category)
                    if cap is None or not _taint_quarantined(
                            cap, target_path or raw_key or key):
                        self._grant_live_allow_write()
                        return True, ""
                if category in (security.CAT_SHELL,
                                security.CAT_TEST_EXECUTION) and \
                        _shell_request_covered(
                            self.run_allow, self.session_allow, category,
                            shell_cmd, scope_root):
                    cap = security._CATEGORY_CAPABILITY.get(category)
                    if cap is None or not _taint_quarantined(
                            cap, target_path or shell_cmd or key):
                        return True, ""
                if ((category, key) in self.run_allow
                        or (category, key) in self.session_allow):
                    # A write-escalation grant is session-wide for safe
                    # in-workspace targets only: never let the legacy exact
                    # root-scoped key auto-approve an out-of-tree, sensitive
                    # or protected-config target (Invariant 5).
                    write_scope_ok = True
                    if category == security.CAT_MODE_ESCALATION and \
                            security.is_workspace_write_escalation(
                                raw_key=raw_key, setting_key=setting_key,
                                detail=str(info.get("detail") or "")):
                        write_scope_ok = security.workspace_write_scope_allowed(
                            raw_key=raw_key, setting_key=setting_key,
                            detail=str(info.get("detail") or ""),
                            target_path=target_path,
                            project_root=scope_root)
                    cap = security._CATEGORY_CAPABILITY.get(category)
                    if write_scope_ok and (
                            cap is None or not _taint_quarantined(
                                cap, target_path or raw_key or key)):
                        return True, ""
                if category == security.CAT_EXTERNAL_READ and _external_read_covered(
                        self.run_allow, self.session_allow, key):
                    return True, ""
            self._perm_seq += 1
            pid = f"perm-{self._perm_seq}"
            # WP-91001B: the pre-confirmation summary shown before any mobile
            # approval must carry the exact target/session, diff, consequences
            # and the maximum new spend this run may still incur.
            target_file = target_path or str(info.get("target_file") or "")
            target_session = str(info.get("target_session")
                                 or self.session_id or "")
            consequences = str(info.get("consequences")
                               or info.get("warning") or "").strip()
            if not consequences:
                consequence_target = (target_file
                                      or str(info.get("detail") or "").strip()
                                      or str(info.get("action_summary") or "")
                                      .strip() or category)
                consequences = (
                    "Approving lets the paused action proceed: "
                    + consequence_target[:300])
            max_new_spend = info.get("max_new_spend")
            if max_new_spend is None:
                max_new_spend = info.get("max_spend")
            if max_new_spend is None:
                try:
                    cap = float(getattr(eff_cfg, "max_cost", 0.0) or 0.0) \
                        if eff_cfg is not None else 0.0
                    spent = 0.0
                    client_obj = getattr(self, "client", None)
                    if client_obj is not None and isinstance(
                            getattr(client_obj, "stats", None), dict):
                        spent = float(client_obj.stats.get("cost") or 0.0)
                    max_new_spend = round(max(0.0, cap - spent), 4) \
                        if cap > 0 else 0.0
                except (TypeError, ValueError, AttributeError):
                    max_new_spend = 0.0
            req = {"id": pid, "session_id": self.session_id, "category": category,
                   "action_summary": str(info.get("action_summary") or ""),
                   "detail": str(info.get("detail") or ""),
                   "risk_level": str(info.get("risk_level") or "medium"),
                   "reason": str(info.get("reason") or ""),
                   "setting_key": setting_key,
                   "suggested_pattern": str(info.get("suggested_pattern") or ""),
                   "project_root": str(info.get("project_root") or ""),
                   "key": key, "created_at": time.time(),
                   "diff_preview": diff_preview,
                   "diff_hunk": diff_preview,
                   "target_path": target_path,
                   "target_file": target_file,
                   "target_session": target_session,
                   "consequences": consequences,
                   "max_new_spend": max_new_spend,
                   "always_allow_blocked": always_allow_blocked,
                   "always_allow_block_reason": always_allow_block_reason,
                   "service_ports": list(service_ports),
                   "service_cli": service_cli}
            if category == security.CAT_SECRET_CONFIRMATION:
                # Plan 08 self-hosting fix: dedicated outbound-secret choices.
                # Payload carries only masked findings (never raw values).
                req.update({
                    "secret_confirmation": True,
                    "choices": list(
                        info.get("choices")
                        or security.SECRET_CONFIRMATION_ACTIONS),
                    "default_decision": security.SECRET_DECISION_REDACT,
                    "always_allow_blocked": True,
                    "always_allow_block_reason": str(
                        info.get("always_allow_block_reason")
                        or "Secret confirmation never persists a global allow."),
                })
            if ext_broker:
                # WP-9906B: two-step cautionary gate payload (exact targets,
                # counts, sizes, reversibility and hard-denylist markers).
                req.update({
                    "two_step": True,
                    "one_shot": bool(info.get("one_shot")),
                    "operation": ("move" if category == "external_move"
                                  else "delete"),
                    "targets": [
                        dict(t) if isinstance(t, dict)
                        else {"src": str(t)} for t in ext_targets],
                    "canonical_paths": [str(p) for p in ext_canonical],
                    "item_count": info.get("item_count")
                    if isinstance(info.get("item_count"), int)
                    and not isinstance(info.get("item_count"), bool)
                    else (len(ext_targets) or len(ext_canonical)),
                    "total_size": info.get("total_size")
                    if isinstance(info.get("total_size"), (int, float))
                    and not isinstance(info.get("total_size"), bool)
                    else None,
                    "permanent_delete": bool(info.get("permanent_delete")),
                    "undo_available": bool(info.get("undo_available")),
                    "warning": str(info.get("warning") or ""),
                    "review_label": str(info.get("review_label") or ""),
                    "hard_denied": bool(info.get("hard_denied")),
                    "protected_host": bool(info.get("protected_host")),
                    "zero_override": bool(info.get("zero_override")),
                    "denylist_hits": [
                        str(h) for h in info.get("denylist_hits")
                        if isinstance(h, (str, Path))]
                    if isinstance(info.get("denylist_hits"), (list, tuple))
                    else [],
                    "override_allowed": info.get("override_allowed"),
                    "entry_count": info.get("entry_count")
                    if isinstance(info.get("entry_count"), int)
                    and not isinstance(info.get("entry_count"), bool)
                    else 0,
                })
            slot = {"event": threading.Event(), "decision": "", "req": req}
            slot_key = (self.session_id, pid)
            self._perm_slots[slot_key] = slot
            self._refresh_pending_locked()
            job = self.job
            if job is not None and job.active:
                # WP-9704: entering a human permission wait (including the
                # pre-run route-escalation confirmation) pauses/resets the
                # stall clock immediately, not only on the next watchdog tick.
                job.stall_reset_at = time.time()
        self.bus.publish("permission", request=dict(req))
        self._notify_permission(req)
        self._persist_session_status("waiting_permission")
        self.bus.publish("status")
        deadline = time.time() + PERMISSION_TIMEOUT
        # Short waits keep the thread interruptible by Stop (same rhythm as
        # `ask_user`); a cancelled job is a clean denial, not a crash. Only an
        # ACTIVE job's cancellation interrupts this wait: a review applied
        # after its job already ended (job.active is False) must still wait for
        # the browser modal instead of being auto-denied by the leftover
        # `cancelled` flag (B11).
        # GUI-05: a request queued behind another modal pauses its 120s
        # deadline until it becomes the active modal (the oldest pending slot).
        while not slot["event"].wait(0.5):
            now = time.time()
            with self.lock:
                active = (self.pending_permission is not None
                          and self.pending_permission.get("id") == pid)
            if active:
                if now > deadline:
                    break
            else:
                deadline = now + PERMISSION_TIMEOUT
            if job is not None and job.active and job.cancelled:
                break
        decision = slot["decision"]
        with self.lock:
            self._perm_slots.pop(slot_key, None)
            self._refresh_pending_locked()
            if self.job is not None and self.job.active:
                self.job.stall_reset_at = time.time()
        if category == security.CAT_SECRET_CONFIRMATION:
            canonical = security.map_secret_confirmation_decision(
                decision, allowed=bool(decision) and decision not in (
                    "deny", "cancel"))
            self.bus.publish("status")
            if canonical == security.SECRET_DECISION_CANCEL:
                return False, security.SECRET_DECISION_CANCEL
            # Never cache a run/session/global grant for raw secret sending.
            # allow_session/allow_always map to session-scoped auto-redaction;
            # allow_once maps to explicit acknowledge for THIS request only.
            return True, canonical
        if decision == "allow_once":
            if ext_broker and (
                    req.get("hard_denied") or req.get("protected_host")
                    or req.get("zero_override")
                    or (isinstance(req.get("denylist_hits"), list)
                        and req.get("denylist_hits"))
                    or req.get("override_allowed") is False):
                # WP-9906B: hard-denylisted/protected targets are never
                # approvable, even once (fail closed).
                self.bus.publish("status")
                return False, security.DENIED_MESSAGE
            if category == security.CAT_LOCAL_SERVICE:
                self._record_local_service_ports(service_ports)
            self.bus.publish("status")
            return True, ""
        if decision in ("allow_run", "allow_session"):
            if ext_broker:
                # WP-9906B: strictly one-shot — session/run grants are never
                # created for external move/delete (fail closed).
                self.bus.publish("status")
                return False, security.DENIED_MESSAGE
            if category == security.CAT_EXTERNAL_WRITE:
                if not _is_external_write_blocked(
                        key, target_path, always_allow_blocked):
                    with self.lock:
                        if decision == "allow_session":
                            self.session_allow.add((category, key))
                        else:
                            self.run_allow.add((category, key))
            elif category == security.CAT_LOCAL_SERVICE:
                with self.lock:
                    if decision == "allow_session":
                        self.session_allow.add((category, key))
                    else:
                        self.run_allow.add((category, key))
                self._record_local_service_ports(service_ports)
            else:
                with self.lock:
                    if decision == "allow_session":
                        self.session_allow.add((category, key))
                    else:
                        self.run_allow.add((category, key))
                if (category == security.CAT_MODE_ESCALATION
                        and decision == "allow_session"
                        and security.workspace_write_scope_allowed(
                            raw_key=raw_key, setting_key=setting_key,
                            detail=str(info.get("detail") or ""),
                            target_path=target_path,
                            project_root=scope_root)):
                    with self.lock:
                        self.session_allow.add(
                            (security.CAT_MODE_ESCALATION,
                             security.WORKSPACE_WRITE_SENTINEL))
                    self._grant_live_allow_write()
                elif (decision == "allow_session"
                      and category in (security.CAT_SHELL,
                                       security.CAT_TEST_EXECUTION)):
                    fam = security.shell_command_family(shell_cmd)
                    if fam:
                        with self.lock:
                            self.session_allow.add(
                                (category,
                                 security.SHELL_FAMILY_PREFIX + fam))
            self.bus.publish("status")
            return True, ""
        if decision == "allow_sandbox_shell":
            if ext_broker or category not in (
                    security.CAT_SHELL, security.CAT_TEST_EXECUTION) \
                    or not security.sandbox_workspace_shell_allowed(
                        shell_cmd, root=scope_root):
                self.bus.publish("status")
                return False, security.DENIED_MESSAGE
            with self.lock:
                self.session_allow.add((category, key))
                self.session_allow.add(
                    (category, security.SANDBOX_WORKSPACE_SHELL_SENTINEL))
            fam = security.shell_command_family(shell_cmd)
            if fam:
                with self.lock:
                    self.session_allow.add(
                        (category, security.SHELL_FAMILY_PREFIX + fam))
            self.bus.publish("status")
            return True, ""
        if decision == "allow_always":
            if ext_broker:
                # WP-9906B: no Always Allow exists for external move/delete
                # (fail closed, never persist or flip a config knob).
                self.bus.publish("status")
                return False, security.DENIED_MESSAGE
            if category == security.CAT_EXTERNAL_WRITE:
                if not _is_external_write_blocked(
                        key, target_path, always_allow_blocked):
                    with self.lock:
                        self.session_allow.add((category, key))
                    try:
                        security.save_trusted_external_write_root(
                            str(req.get("project_root") or ""), Path(key))
                    except (OSError, ValueError):
                        pass
            elif category == security.CAT_LOCAL_SERVICE:
                # Never persist CAT_LOCAL_SERVICE into broad shell rules;
                # scope to exact session key and record approved ports.
                with self.lock:
                    self.session_allow.add((category, key))
                self._record_local_service_ports(service_ports)
            else:
                self._always_allow(category, key, setting_key)
                if category == security.CAT_EXTERNAL_READ:
                    # Persist the resolved external directory root as an
                    # Always-Allow for this project (overly broad roots are
                    # refused by save_trusted_external_root). The live session
                    # grant is recorded either way, so this run proceeds.
                    try:
                        security.save_trusted_external_root(
                            str(req.get("project_root") or ""), Path(key))
                    except (OSError, ValueError):
                        pass
            self.bus.publish("status")
            return True, ""
        if decision == "allow_project":
            if ext_broker:
                self.bus.publish("status")
                return False, security.DENIED_MESSAGE
            self._allow_project_pattern(req)
            self.bus.publish("status")
            return True, ""
        self.bus.publish("status")
        if not decision:               # timeout or Stop: deny in the safe direction
            self.add_message(
                "system",
                f"Permission request ({security.CATEGORY_LABELS.get(category, category)}) "
                "went unanswered and was denied; the run continues without it.",
                kind="permission_timeout")
        return False, security.DENIED_MESSAGE

    def _always_allow(self, category: str, key: str,
                      setting_key: str = "") -> None:
        """Apply an "Always Allow" decision: flip the matching config knob on
        the live config (so this run never asks again) and persist it to the
        user config when one exists. A request may name its own knob through
        `setting_key` (the web tools set `enable_web`); otherwise the knob
        comes from the category table. Categories without a knob (a specific
        sensitive file) are remembered for the GUI session."""
        if category == security.CAT_EXTERNAL_WRITE:
            if not _is_external_write_blocked(key):
                with self.lock:
                    self.session_allow.add((category, key))
            return
        if category == security.CAT_LOCAL_SERVICE:
            with self.lock:
                self.session_allow.add((category, key))
            return
        setting = setting_key or {security.CAT_WEB: "allow_fetch",
                                  security.CAT_SHELL: "allow_shell",
                                  security.CAT_PACKAGE_INSTALL:
                                      "auto_install_deps",
                                  security.CAT_TEST_EXECUTION:
                                      "enable_run_test_in_gather",
                                  }.get(category)
        with self.lock:
            cfg = self.cfg
        targets = [cfg] if cfg is not None else []
        sess = session_ctx.current_session()
        if sess is not None and sess.cfg is not None and sess.cfg is not cfg:
            targets.append(sess.cfg)
        for target_cfg in targets:
            if setting:
                try:
                    setattr(target_cfg, setting, True)
                    if category == security.CAT_WEB and key:
                        hosts = tuple(getattr(target_cfg, "fetch_allowed_hosts", ()) or ())
                        if "*" not in hosts and key not in hosts:
                            target_cfg.fetch_allowed_hosts = tuple(hosts) + (key,)
                except (TypeError, AttributeError):
                    pass
        changes = {setting: True} if setting else {}
        if category == security.CAT_WEB and key and cfg is not None:
            hosts = tuple(getattr(cfg, "fetch_allowed_hosts", ()) or ())
            if "*" not in hosts and key not in hosts:
                changes["fetch_allowed_hosts"] = list(hosts) + [key]
        if changes:
            try:                                    # best effort: in-memory wins
                from . import settings_api
                settings_api.apply_changes("user", None, changes, [])
            except _GUI_CORE_ERRORS as exc:
                logger.debug("Could not persist GUI settings: %s", exc)
                pass
        with self.lock:
            self.session_allow.add((category, key))

    def _allow_project_pattern(self, req: dict) -> None:
        """Apply an "Allow '<pattern>' in this project" decision: record the
        scoped rule on the live config (matching commands in this project
        never ask again, even across runs) and persist it to the user
        config's `shell_allowlist_by_project` map. The exact command is also
        session-allowed, so this run proceeds even if the write fails."""
        pattern = str(req.get("suggested_pattern") or "")
        root = str(req.get("project_root") or "")
        if not pattern or not root:
            return
        key = security.normalize_project_root(root)
        sess = session_ctx.current_session()
        with self.lock:
            targets = [self.cfg] if self.cfg is not None else []
            if sess is not None and sess.cfg is not None and sess.cfg is not self.cfg:
                targets.append(sess.cfg)
            for cfg in targets:
                if key:
                    mapping: dict = {}
                    for k, v in (getattr(cfg, "shell_allowlist_by_project",
                                         None) or {}).items():
                        nk = security.normalize_project_root(k)
                        if nk:
                            mapping[nk] = tuple(v or ())
                    pats = mapping.get(key, ())
                    if pattern not in pats:
                        mapping[key] = pats + (pattern,)
                    cfg.shell_allowlist_by_project = mapping
            self.session_allow.add((str(req.get("category") or ""),
                                    str(req.get("key") or "")))
        try:                                    # best effort: in-memory wins
            config_mod.add_project_shell_pattern(root, pattern)
        except (OSError, ValueError, TypeError, RuntimeError) as exc:
            logger.debug("Could not save project shell pattern: %s", exc)
            pass

    def decide_permission(
        self, pid: str, decision: str, *, session_id: str | None = None
    ) -> tuple[bool, str]:
        """Answer a pending request from the browser. Returns (ok, detail)."""
        if session_id is not None and str(session_id) != self.session_id:
            return False, "session mismatch"
        slot_key = (self.session_id, str(pid))
        with self.lock:
            slot = self._perm_slots.get(slot_key)
            if slot is None:
                return False, "This permission request is no longer pending."
            req = dict(slot.get("req") or {})
            slot["decision"] = decision
            self._perm_slots.pop(slot_key, None)
            self._refresh_pending_locked()
            still_pending = bool(self._perm_slots)
            job_active = self.job is not None and self.job.active
        slot["event"].set()
        if not still_pending and job_active:
            self._persist_session_status("running")
        self.bus.publish(
            "permission_decided",
            id=pid,
            session_id=self.session_id,
            decision=decision,
        )
        self.bus.publish("status")
        # C5-M8: an "Always Allow" on a hard-blocked host path cannot be
        # persisted. Report the refusal reason back to the browser and log a
        # notice, so the user gets explicit feedback instead of a silent no-op
        # (the single edit is still approved for this run).
        refusal_reason = ""
        if decision == "allow_always" \
                and req.get("category") == security.CAT_EXTERNAL_WRITE:
            refusal_reason = _external_write_always_allow_refusal(req)
            if refusal_reason:
                logger.warning(
                    "Always Allow refused for external write target %r: %s",
                    req.get("target_path") or req.get("key"), refusal_reason)
                try:
                    self.add_message(
                        "system",
                        "Always Allow could not be saved for this external "
                        f"write ({refusal_reason}); this single edit is still "
                        "approved.",
                        kind="permission_warning")
                except _GUI_CORE_ERRORS as exc:
                    logger.debug(
                        "Could not post Always-Allow refusal notice: %s", exc)
        return True, refusal_reason

    def deny_all_permissions(self, reason: str = "") -> int:
        """Answer every open request with a denial (server shutdown, job
        teardown). Returns how many waiters were released."""
        with self.lock:
            slots = list(self._perm_slots.values())
            self._perm_slots.clear()
            self._refresh_pending_locked()
        for slot in slots:
            slot["decision"] = "deny"
            slot["event"].set()
        if slots:
            self.bus.publish("status")
        return len(slots)

    # --- questions and steering -----------------------------------------------

    def ask_user(self, text: str) -> str:
        """The model's `question` action: show it in the chat and block until
        the user answers (an empty answer lets the model choose)."""
        with self.lock:
            self._qid += 1
            qid = self._qid
            slot = {"event": threading.Event(), "answer": ""}
            self._answers[qid] = slot
            job = self.job
            if job is not None and job.active:
                job.stall_reset_at = time.time()
        msg = self.add_message("question", text, qid=qid, answered=False)
        with self.lock:
            self.question_mid = msg["id"]
        self.bus.publish("status")
        deadline = time.time() + QUESTION_TIMEOUT
        # Short waits keep the thread interruptible by Stop.
        while not slot["event"].wait(0.5):
            if time.time() > deadline or (job is not None and job.cancelled):
                break
        with self.lock:
            self._answers.pop(qid, None)
            self.question_mid = 0
            if self.job is not None and self.job.active:
                self.job.stall_reset_at = time.time()
        if not slot["event"].is_set():
            self.set_message(msg["id"], answered=True, answer="")
        self.bus.publish("status")
        return slot["answer"]

    def answer_question(self, qid: int, text: str) -> bool:
        with self.lock:
            slot = self._answers.get(qid)
            mid = self.question_mid
        if slot is None:
            return False
        slot["answer"] = text.strip()
        self.set_message(mid, answered=True, answer=slot["answer"])
        with self.lock:
            if self.job is not None and self.job.active:
                self.job.stall_reset_at = time.time()
        slot["event"].set()
        return True

    def steer(self, text: str) -> None:
        self.steer_queue.put(text.strip()[:500])
        self.add_message("user", text.strip(), kind="steer",
                         delivered=False)

    def ensure_control(self):
        """Return (creating on first use) this session's WP-9316 control plane."""
        with self.lock:
            if self.control is None:
                from .. import steering
                self.control = steering.ControlPlane(
                    root_task_id=str(self.session_id or ""))
            return self.control

    # --- review -------------------------------------------------------------

    def _review_message_id(self, rid):
        # Thread JSON renumbers message ids on load (and after truncation).
        return next((m["id"] for m in reversed(self.messages)
                     if m.get("role") == "review" and m.get("review_id") == rid), 0)

    def _save_review(self, rv: Review) -> None:
        """Persist data, never a writer, a permission grant or a decision."""
        if rv.root is None or rv.on_discard is not None:
            # Post-build keep/discard callbacks have already changed disk;
            # they cannot safely be replayed as ordinary proposed writes.
            return
        with self.lock:
            rec = self.threads.get(rv.thread_id)
            if rec is None or rv.outcome:
                return
            sid = rec.get("session_store_id", "")
        try:
            data = {
                "version": 1, "pending": True, "review_id": rv.review_id,
                "id": rv.id, "root": str(rv.root), "session_id": rv.session_id,
                "thread_id": rv.thread_id, "session_store_id": sid,
                "root_task_id": rv.root_task_id, "preimages": rv.preimages,
                "task": rv.task, "partial_ok": rv.partial_ok,
                "clause_texts": rv.clause_texts, "edited": list(rv.edits),
                "diffs": [asdict(fd) for fd in rv.diffs],
            }
            fileio.write_bytes(_review_path(rv.review_id),
                               json.dumps(data).encode("utf-8"), mode=0o600)
        except (OSError, TypeError, ValueError) as exc:
            logger.warning("Could not save pending review %s: %s", rv.review_id, exc)
            return
        with self.lock:
            rec["review_ref"] = rv.review_id
        self.save_active_thread(force=True)

    def _recover_review(self) -> None:
        """Reattach only this session's pending proposal, without rebasing it."""
        with self.lock:
            rec = self.threads.get(self.thread_id) or {}
            ref = rec.get("review_ref")
            if not ref or self.root is None or self.review is not None:
                return
            root = self.root
            sid = rec.get("session_store_id", "")
        try:
            root = Path(root).resolve()
            data = json.loads(_review_path(ref).read_text(encoding="utf-8"))
            if (data["version"] != 1 or data["pending"] is not True
                    or data["review_id"] != ref or data["root"] != str(root)
                    or data["session_id"] != self.session_id
                    or data["thread_id"] != rec["id"]
                    or data["session_store_id"] != sid):
                return
            diffs = []
            for item in data["diffs"]:
                item["rows"] = [review_mod.Row(**row) for row in item["rows"]]
                item["hunks"] = [review_mod.Hunk(**h) for h in item["hunks"]]
                fd = review_mod.FileDiff(**item)
                if review_mod.is_sensitive_diff(fd):
                    raise ValueError("sensitive review path")
                diffs.append(fd)

            def writer():
                backup = (workspace.new_backup_dir(root, unique=True)
                          if getattr(self.cfg, "backup", True) else None)
                return review_mod.write_files(root, diffs, backup)

            rv = Review(int(data["id"]), data["task"], diffs, writer,
                        partial_ok=data["partial_ok"], clause_texts=data["clause_texts"],
                        session_id=self.session_id, thread_id=rec["id"],
                        review_id=ref, root=root)
            rv.root_task_id = data["root_task_id"]
            rv.preimages = dict(data["preimages"])
            rv.edits = {fd.rel: fd.after_text for fd in diffs if fd.rel in data["edited"]}
        except _GUI_CORE_ERRORS as exc:
            logger.warning("Cannot reopen pending review %s: %s", ref, exc)
            return
        with self.lock:
            if self.threads.get(self.thread_id) is not rec or rec.get("review_ref") != ref:
                return
            rv.mid = self._review_message_id(rv.id)
            self._rid = max(self._rid, rv.id)
            self.review = rec["_review"] = rv
            self.review_queue.bind(rv)
            self.last_job_done = False
        self.bus.publish("review", id=rv.id)

    def stage_review(self, rv_args: dict) -> Review:
        # Publish the transcript before exposing `self.review`. A polling
        # client treats "review is pending" as "the transcript already says
        # so": if the review became visible first, `/api/state` could return
        # the card without the "Staged changes..." line (the two are read by
        # separate calls in the state handler).
        rv_args = dict(rv_args or {})
        # D10: secret/credential files never reach the review page, the JSON
        # preview or the write step.
        diffs = rv_args.get("diffs") or []
        # Preserve the list captured by the loop writer even when filtering.
        diffs[:] = review_mod.filter_sensitive_diffs(diffs)
        # WP-8103: collapse canonical-path duplicates (./a.py vs a.py) with
        # their hunks merged in order, so the page shows one entry per file
        # and the sign-off writes the union of every hunk exactly once.
        rv_args["diffs"], dup_errors = review_mod.dedupe_review_diffs(
            diffs)
        self._ensure_threads_loaded()
        with self.lock:
            if self.review is not None and not self.review.outcome:
                raise ValueError("Resolve the pending review before staging another.")
            self._rid += 1
            rv = Review(self._rid, session_id=self.session_id,
                        thread_id=self.thread_id, **rv_args)
            root = self.root
        if root is not None:
            rv.root = Path(root).resolve()
            ctx = checkpoints._peek_active_effect_run(rv.root) or {}
            rv.root_task_id = str(ctx.get("root_task_id") or "")
            _pin_review(rv)
        n = len([d for d in rv.diffs if not d.removed_source])
        total_h = sum(len(getattr(d, "hunks", ()) or ())
                      for d in rv.diffs if not d.removed_source)
        msg = self.add_message("review", rv.task, review_id=rv.id, files=n,
                               outcome="", hunks_total=total_h)
        rv.mid = msg["id"]
        # A plain transcript line next to the card, so the chat history of a
        # run reads: prompt -> ... -> "Staged changes across N file(s)".
        self.add_message("assistant",
                         f"Staged changes across {n} file(s) for review.",
                         kind="review_staged", review_id=rv.id, files=n)
        with self.apply_lock:
            with self.lock:
                if rv.thread_id != self.thread_id or root != self.root:
                    raise RuntimeError("The active thread changed during review staging.")
                self.review = self.threads[self.thread_id]["_review"] = rv
                self.review_queue.bind(rv)
                self.last_job_done = False
                if self.job is not None and self.job.active:
                    self.job.stall_reset_at = time.time()
            self._save_review(rv)
            self._persist_session_status("waiting_review")
        self.bus.publish("review", id=rv.id)
        return rv

    def review_meta(self, rv: Review | None = None) -> dict | None:
        with self.lock:
            rv = rv or self.review
            if rv is None:
                return None
            return {
                "id": rv.id, "review_id": rv.review_id,
                "task": rv.task, "outcome": rv.outcome,
                "detail": rv.detail, "partial_ok": rv.partial_ok,
                "pending": not rv.outcome,
                "clause_texts": rv.clause_texts,
                "unaccepted": rv.unaccepted,
                "accepted_hunks": dict(getattr(rv, "accepted_hunks", {}) or {}),
                "files": [{
                    "rel": d.rel, "added": d.added, "removed": d.removed,
                    "message": d.message, "source": d.removed_source,
                    "renames_from": list(d.renames_from),
                    "edited": d.rel in rv.edits,
                    "clauses": list(getattr(d, "clauses", ())),
                    "hunks": pack_hunks(getattr(d, "hunks", ())),
                    "accepted_hunks": (
                        list(d.hunk_selection)
                        if getattr(d, "hunk_selection", None) is not None
                        else None),
                } for d in rv.diffs],
            }

    def _find_diff(self, rv: Review, rel: str):
        for d in rv.diffs:
            if d.rel == rel:
                return d
        return None

    def review_file(self, rid: int, rel: str) -> dict | None:
        with self.lock:
            rv = self.review
            if rv is None or rv.id != rid:
                return None
            fd = self._find_diff(rv, rel)
            if fd is None:
                return None
            after = rv.edits.get(rel, fd.after_text)
            return {"rel": fd.rel, "rows": pack_rows(fd.rows),
                    "after": after, "added": fd.added,
                    "removed": fd.removed, "message": fd.message,
                    "hunks": pack_hunks(getattr(fd, "hunks", ()))}

    def review_rediff(self, rid: int, rel: str, text: str) -> dict | None:
        """Store the user's hand-edited version of a proposed file and return
        its diff against the original."""
        with self.apply_lock:
            with self.lock:
                rv = self.review
                if rv is None or rv.id != rid:
                    return None
                out = staged_review_rediff(rv, rel, text)
            if out:
                self._save_review(rv)
            return out

    def review_reload(self, rid: int) -> dict | None:
        """Re-read target files from disk and recompute the staged review's
        diffs and SHA baselines so external-edit conflicts can be resolved."""
        with self.apply_lock:
            with self.lock:
                rv = self.review
                if rv is None or rv.id != rid or rv.outcome:
                    return None
            old = rv.preimages.copy()
            reloaded = _reload_diffs_from_disk(rv.diffs, rv.edits, rv.root)
            _pin_review(rv)
            reloaded.extend(rel for rel, pin in rv.preimages.items()
                            if old.get(rel) != pin and rel not in reloaded)
            rv.accepted_hunks = {}
            self._save_review(rv)
        self.bus.publish("review", id=rv.id)
        return {"review": self.review_meta(rv), "reloaded_files": reloaded}

    def _is_external_review_path(self, rel: str) -> bool:
        """True when a review diff's `rel` is an explicit absolute path that
        resolves OUTSIDE the open project root -- an external edit the
        CAT_EXTERNAL_WRITE pipeline must authorize (mirrors
        `edits.commit_batch._external_edit_rel`). A relative path, and an
        absolute path that stays inside the root, are ordinary in-root files."""
        raw = str(rel or "").strip()
        try:
            p = Path(raw).expanduser()
        except (TypeError, ValueError):
            return False
        if not p.is_absolute():
            return False
        with self.lock:
            root = self.root
        if root is None:
            return True
        try:
            p.resolve().relative_to(Path(root).resolve())
            return False
        except (OSError, ValueError):
            return True

    def _write_external_review_diff(self, d) -> tuple[bool, str]:
        """Apply one external review diff through the CAT_EXTERNAL_WRITE
        pipeline (strict resolve, host denylist, secret scan, scrubbed before/
        after diff, diff-gated broker approval, preimage backup, atomic write).
        Returns ``(ok, detail)``. `d.after_text` is the full proposed content."""
        from ..tools import write as write_mod
        with self.lock:
            root = self.root
            cfg = self.cfg
        if root is None:
            return False, f"refusing to write outside the project root: {d.rel}"
        if cfg is None:
            cfg = config_mod.Config()
        index = type("_ExtIndex", (), {"root": Path(root)})()
        text = str(getattr(d, "after_text", "") or "")
        info = write_mod.apply_external_edit(
            index, cfg, str(d.rel), text, dry_run=False)
        message = str(info.get("message") or "")
        if not info.get("ok"):
            return False, message or security.EXTERNAL_WRITE_DENIED_MESSAGE
        return True, message

    def decide_review(self, rid: int, action: str, files: list[str] | None,
                      accepted_hunks: dict | None = None):
        """Apply or reject the staged review. Returns (ok, detail).

        `accepted_hunks` ({rel: [hunk indices]}) narrows individual files to
        some of their hunks; a file absent from the map is accepted whole.
        A refused hunk selection (e.g. one that would break syntax) leaves
        the staged diffs untouched so the review stays retryable."""
        with self.apply_lock:
            with self.lock:
                rv = self.review
                if rv is None or rv.id != rid or rv.outcome:
                    return False, "This review is no longer valid."
                root = self.root
                # Legacy in-memory Review instances have no binding. All GUI
                # staged and recovered reviews carry the full owner tuple.
                if rv.thread_id and (rv.thread_id != self.thread_id
                                     or rv.session_id != self.session_id):
                    return False, "This review belongs to another session or thread."
            if rv.thread_id and rv.root != (Path(root).resolve() if root is not None else None):
                return False, "This review belongs to another project."
            if action in ("reject", "cancel", "discard"):
                self._finish_review(rv, "cancelled", "No files were changed.",
                                    discard=True)
                self.add_message("assistant", "Rejected staged changes",
                                 kind="review_rejected", review_id=rv.id)
                return True, rv.detail
            if action != "apply":
                return False, "An explicit apply or reject decision is required."
            hmap = accepted_hunks if isinstance(accepted_hunks, dict) else {}
            # DAT-01: capture the staged diffs and hunk bookkeeping BEFORE any
            # mutation, so a failed writer can always restore them (a partial
            # accept, a hand edit, or an external write must never leave the
            # unchecked files or hunk selections destroyed).
            with self.lock:
                snapshot = list(rv.diffs)
                fd_snap = [(d, d.after_text,
                            getattr(d, "added", None),
                            getattr(d, "removed", None),
                            getattr(d, "hunk_selection", None))
                           for d in rv.diffs]
                unaccepted_snap = list(getattr(rv, "unaccepted", None) or [])
                accepted_hunks_snap = dict(
                    getattr(rv, "accepted_hunks", None) or {})

            def _restore_review():
                with self.lock:
                    rv.diffs[:] = snapshot
                    for d, after, added, removed, sel in fd_snap:
                        d.after_text = after
                        if added is not None:
                            d.added = added
                        if removed is not None:
                            d.removed = removed
                        if hasattr(d, "hunk_selection"):
                            d.hunk_selection = sel
                    rv.unaccepted = list(unaccepted_snap)
                    rv.accepted_hunks = dict(accepted_hunks_snap)

            def _rollback_external_writes(count: int) -> None:
                # DAT-02: revert the external files just written (their exact
                # preimages are held in external_backups), best effort.
                if count <= 0:
                    return
                try:
                    from .. import external_backups
                except ImportError:
                    return
                with self.lock:
                    root = self.root
                if root is None:
                    return
                for _ in range(count):
                    try:
                        external_backups.undo_last_external_write(root)
                    except Exception:
                        break

            if rv.partial_ok and (files is not None or hmap):
                keep = (set(files) if files is not None
                        else {d.rel for d in rv.diffs if not d.removed_source})
                with self.lock:
                    all_clauses = {c for d in rv.diffs if not d.removed_source
                                   for c in getattr(d, "clauses", ())}
                    kept = [d for d in rv.diffs if not d.removed_source
                            and d.rel in keep and hmap.get(d.rel) != []]
                    sources = {src for d in kept for src in getattr(d, "renames_from", ())}
                    kept.extend(d for d in rv.diffs if d.removed_source
                                and (rv.root is None or d.rel in sources))
                    if not any(not d.removed_source for d in kept):
                        return False, ("Select at least one file or hunk to accept."
                                       if hmap else
                                       "Select at least one file to accept.")
                    rv.diffs[:] = kept
                    for d in rv.diffs:
                        if d.rel in rv.edits:
                            d.after_text = rv.edits[d.rel]
                    if hmap:
                        ok, detail = review_mod.apply_hunk_selection(
                            rv.diffs, hmap)
                        if not ok:
                            _restore_review()
                            return False, detail
                    kept_clauses: set[str] = set()
                    for d in rv.diffs:
                        if d.removed_source:
                            continue
                        d_hunks = getattr(d, "hunks", None) or []
                        d_sel = getattr(d, "hunk_selection", None)
                        if d_sel is not None and d_hunks and len(d_sel) < len(d_hunks):
                            hc = review_mod.hunk_clauses_for_file(
                                d, rv.clause_texts)
                            for hi in d_sel:
                                kept_clauses.update(hc.get(hi, ()))
                        else:
                            kept_clauses.update(getattr(d, "clauses", ()))
                    # R8: a clause none of whose files/hunks was accepted stays
                    # flagged, so the sign-off records what is still open.
                    rv.unaccepted = sorted(all_clauses - kept_clauses)
                    rv.accepted_hunks = {}
                    for d in rv.diffs:
                        if d.removed_source:
                            continue
                        d_sel = getattr(d, "hunk_selection", None)
                        if d_sel is not None:
                            rv.accepted_hunks[d.rel] = list(d_sel)
                        elif d.rel in hmap:
                            rv.accepted_hunks[d.rel] = sorted(set(hmap[d.rel]))
            elif rv.edits:
                for d in rv.diffs:
                    if d.rel in rv.edits:
                        d.after_text = rv.edits[d.rel]
            try:
                images = _checked_review_images(rv)
            except (security.SecurityError, ValueError, OSError) as exc:
                _restore_review()
                return False, (f"Not written: review preimage conflict: {exc}. "
                               "Reload the review and inspect the new diff before applying.")
            capture = bool(images and getattr(self.cfg, "checkpoints", True))
            if capture and (not rv.loop_checkpoint
                            or not checkpoints._peek_active_effect_run(rv.root)):
                try:
                    checkpoints.acquire_pre_run_checkpoint(
                        rv.root, "before GUI review", root_task_id=rv.root_task_id)
                except checkpoints.CheckpointRequiredError as exc:
                    _restore_review()
                    return False, str(exc)

            def _write_selected():
                # The explicit ledger below replaces WP00's generic fileio
                # hooks; recording both breaks the undo pre/post image chain.
                guard = (checkpoints._suppress_effect_capture() if capture
                         else contextlib.nullcontext())
                try:
                    with guard:
                        selected = [d.rel for d in rv.diffs if not d.removed_source]
                        return review_mod._call_staged_writer(
                            rv.writer, rv.diffs, selected, rv.accepted_hunks)
                except Exception as exc:
                    return False, f"Review write failed: {exc}"

            # B3 (P0): an external (out-of-root) file staged for review must
            # route through the CAT_EXTERNAL_WRITE pipeline (diff-gated
            # approval + preimage backup) on Apply. The ordinary review writer
            # (`review.write_files`) refuses absolute paths as "unsafe", so an
            # external edit used to be silently dropped with no permission
            # modal and no file written.
            external = [d for d in rv.diffs
                        if not d.removed_source
                        and self._is_external_review_path(d.rel)]
            if external:
                internal = [d for d in rv.diffs if d not in external]
                # Authorize and write external files first, so a denial rejects
                # the whole sign-off before any in-root file is touched. Their
                # preimages are captured in external_backups, so a later in-root
                # failure can roll them back (DAT-02).
                ext_notes: list[str] = []
                ext_written = 0
                for d in external:
                    ok_ext, note_ext = self._write_external_review_diff(d)
                    if not ok_ext:
                        _rollback_external_writes(ext_written)
                        _restore_review()
                        return False, note_ext
                    ext_written += 1
                    if note_ext:
                        ext_notes.append(note_ext)
                detail = ""
                if internal:
                    rv.diffs[:] = internal
                    ok, detail = _write_selected()
                    if not ok:
                        # DAT-02: an in-root file changed on disk (rv.writer
                        # validates its SHAs before writing); roll back the
                        # external files already written and restore the staged
                        # diffs so the review stays retryable, never half-applied.
                        _rollback_external_writes(ext_written)
                        _restore_review()
                        return False, detail
                rv.diffs[:] = external + internal
                if ext_notes:
                    detail = " ".join(
                        [detail] + ext_notes).strip() if detail \
                        else " ".join(ext_notes)
            else:
                ok, detail = _write_selected()
                if not ok:
                    _restore_review()
                    return False, detail
            if capture:
                try:
                    _record_review_effects(rv, images)
                except _GUI_CORE_ERRORS as exc:
                    # The write committed. Never leave a retryable Apply that
                    # would replay it because a post-run checkpoint failed.
                    logger.warning("Could not record review %s: %s", rv.review_id, exc)
                    detail = f"{detail} Warning: undo recording failed: {exc}"
            if rv.unaccepted:
                detail += ("; clause(s) left unaccepted: "
                           + ", ".join(rv.unaccepted))
            self._finish_review(rv, "applied", detail)
            written = [d.rel for d in rv.diffs if not d.removed_source]
            self.add_message("assistant",
                             f"Applied changes to {len(written)} file(s)",
                             kind="review_applied", review_id=rv.id,
                             files=written)
            if rv.unaccepted:
                self.add_message(
                    "assistant",
                    "Clause(s) " + ", ".join(rv.unaccepted)
                    + " left unaccepted by the partial review.",
                    kind="review_clauses_unaccepted", review_id=rv.id,
                    clauses=list(rv.unaccepted))
            # External files are never indexed: reindex only the in-root files.
            self.reindex_written(
                [r for r in written if not self._is_external_review_path(r)])
            return True, detail

    def reindex_written(self, rels: list[str]) -> None:
        """Fold freshly accepted files back into the open index so the Files
        tab and the next run see the new contents right after a review is
        applied. When a job thread was blocked on the review (Task/Edit), the
        loop re-indexes and swaps the result itself; only a review accepted
        with no job running needs to do it here."""
        if not rels:
            return
        with self.lock:
            cfg = self.cfg
            root = self.root
            busy = self.job is not None and self.job.active
        if busy:
            return
        idx = self.idx  # resolve the lazy index outside the lock
        if idx is None or cfg is None:
            return
        from .. import index as index_mod  # lazy: core loads before index
        # WP-9101: batched incremental persistence (one save_files, never a
        # full rewrite or N per-file commits).
        ok_rels = []
        for rel in rels:
            try:
                if index_mod._reindex_file_into(idx, rel, cfg):
                    ok_rels.append(rel)
            except (OSError, ValueError, RuntimeError) as exc:
                logger.debug("Could not reindex moved file %s: %s", rel, exc)
                pass        # a moved/deleted file re-indexes on the next run
        if ok_rels:
            idx.save_files(ok_rels)
            if root is not None:
                security.clear_security_cache(root)
        with self.lock:
            self.index_gen += 1
        self.apply_index(idx)
        self.bus.publish("status")

    def _finish_review(self, rv: Review, outcome: str, detail: str,
                       discard: bool = False) -> None:
        if discard and rv.on_discard is not None:
            try:
                rv.on_discard()
            except Exception as e:      # never hang the waiting job
                detail = f"Discard failed: {e}"
        with self.lock:
            rv.outcome, rv.detail = outcome, detail
            rec = self.threads.get(rv.thread_id)
            if rec and rec.get("_review") is rv:
                rec.pop("review_ref", None)
                rec.pop("_review", None)
            if self.job is not None and self.job.active:
                self.job.stall_reset_at = time.time()
            elif self.last_job_terminal_status in ("", "waiting_review"):
                self.last_job_done = outcome == "applied"
                self.last_job_terminal_status = "success" if self.last_job_done else "cancelled"
                self.phase = "done"
            extra: dict = {"outcome": outcome, "detail": detail}
            if outcome == "applied":
                total_h = 0
                acc_h = 0
                partial_any = False
                for d in rv.diffs:
                    if d.removed_source:
                        continue
                    hs = getattr(d, "hunks", None) or []
                    sel = getattr(d, "hunk_selection", None)
                    if hs:
                        total_h += len(hs)
                        if sel is not None:
                            acc_h += len(sel)
                            if len(sel) < len(hs):
                                partial_any = True
                        else:
                            acc_h += len(hs)
                if total_h and (partial_any or getattr(rv, "accepted_hunks", None)):
                    extra["hunks_accepted"] = acc_h
                    extra["hunks_total"] = total_h
        if rv.root is not None:
            try:
                _review_path(rv.review_id).unlink(missing_ok=True)
            except OSError as exc:
                logger.warning("Could not remove resolved review %s: %s", rv.review_id, exc)
        if self.review is rv:
            self.set_message(rv.mid, **extra)
            self.save_active_thread(force=True)
            self._persist_session_status(self._current_persist_status() or "idle")
        rv.done.set()
        self.bus.publish("review_done", id=rv.id, outcome=outcome)

    # --- snapshots for the browser ---------------------------------------------

    def set_rate_limit(self, fields: dict | None) -> None:
        """Store (or clear) the active rate-limit countdown metadata.

        ``fields`` is the full ``{provider, reset_at, retry_after_s,
        auto_resume, job_id, credential_id, hard_quota}`` record; ``None``
        clears it (call resumed / completed / cancelled). Never raises."""
        with self.lock:
            had = self.rate_limit is not None
            self.rate_limit = dict(fields) if fields else None
            job_active = self.job is not None and self.job.active
            last_term = self.last_job_terminal_status
        if fields:
            self._persist_session_status("paused_rate_limit")
        elif had:
            if job_active:
                self._persist_session_status("running")
            elif last_term == "blocked":
                self._persist_session_status("stopped")

    def clear_rate_limit(self) -> None:
        """Clear the active rate-limit countdown metadata (resume/Stop)."""
        self.set_rate_limit(None)

    def snapshot(self) -> dict:
        self._ensure_threads_loaded()
        status = self.status()          # resolves the project-less theme first
        with self.lock:
            return {"seq": self.bus.seq,
                    "messages": self.messages_snapshot(),
                    "term": self.term, "status": status}

    def files_signature(self) -> str:
        with self.lock:
            idx = self._idx
            root = self.root
            fallback_files = int((self.index_meta or {}).get("files") or 0)
            n = (_index_file_count(idx, fallback_files)
                 if idx is not None else fallback_files)
            gen = self.index_gen
        dir_mtime = 0
        if root is not None:
            try:
                dir_mtime = Path(root).stat().st_mtime_ns
            except OSError:
                dir_mtime = 0
        return f"{gen}:{n}:{dir_mtime}"

    def monorepo_info(self, root: Path | None = None, sig: str = "") -> dict[str, Any]:
        """Cached static monorepo package discovery for `root` keyed by `sig`."""
        empty = {"tools": [], "packages": [], "workspaces": []}
        if root is None:
            return empty
        root_key = str(root)
        with self.lock:
            cached = self._monorepo_cache
        if cached is not None and cached[0] == root_key and cached[1] == sig:
            return dict(cached[2])
        info = workspace.discover_monorepo_packages(root)
        with self.lock:
            self._monorepo_cache = (root_key, sig, info)
        return dict(info)

    def live_telemetry(self, job: Job | None = None) -> dict:
        """WP-9902 live running token/USD telemetry snapshot (additive)."""
        from . import jobs as _jobs_mod
        target = job if job is not None else self.job
        return _jobs_mod.live_telemetry_snapshot(self, target)

    def usage_snapshot(self) -> dict:
        """Fast in-memory usage snapshot for SSE `usage` events (no disk I/O)."""
        with self.lock:
            client = self.client
            if client is None and self.job is not None \
                    and self.job.client is not None:
                client = self.job.client
            stats = dict(getattr(client, "stats", None) or {}) if client is not None else {}
        return {
            "calls": stats.get("calls", 0),
            "tokens_in": stats.get("prompt_tokens", 0),
            "tokens_out": stats.get("completion_tokens", 0),
            "cache_write_tokens": stats.get("cache_write_tokens", 0),
            "cache_hit": cache_hit_ratio(stats) if stats else 0.0,
            "cost": stats.get("cost", 0.0),
            "seconds": stats.get("seconds", 0.0),
        }

    def status(self, *, lite: bool = False) -> dict:
        """The JSON payload the page polls to update itself. `lite` caps the
        live job buffers to their newest `MAX_LITE_LIVE_CHARS` tail and omits
        duplicate/static catalogs."""
        self._ensure_threads_loaded()
        theme = self.user_theme()       # disk read/cache outside the lock
        lang = self.user_language()     # disk read/cache outside the lock
        high_contrast = self.user_high_contrast()
        # Live GPU-lease wait state: read OUTSIDE `self.lock` (it takes the
        # lease manager's own condition lock), then ship a JSON-safe copy.
        lease_info = self.lease_wait_state()
        lease_wait = lease_info.to_dict() if lease_info is not None else False
        with self.lock:
            cfg, client, idx = self.cfg, self.client, self._idx
            root = self.root
            rate_limit = self.rate_limit
        project_opening = bool(root is not None and cfg is None)
        with self.lock:
            project_open = dict(self.project_open) if isinstance(
                getattr(self, "project_open", None), dict) else {
                    "active": False, "phase": "", "label": "",
                    "started": 0.0, "heartbeat": 0.0,
                    "internal_boot": True}
        project_open["internal_boot"] = True
        if cfg is None:
            # No project open yet (either scratchpad or `open_project` is still
            # indexing): the topbar, settings, and image dialog still need global
            # profiles, calibration, and active model instead of empty defaults.
            cfg = self.global_config()
        status_budget_mode = _budget_mode_for_cfg(cfg)
        extras_key = (str(root) if root else "",
                      (cfg.active_profile or "") if cfg else "",
                      (getattr(cfg, "model", "") or "") if cfg else "")
        # Workspace security is a disk scan, so it stays outside the state
        # lock and uses stale-while-revalidate; a run/ack/fix clears the cache.
        try:
            security_payload = security.security_status(
                root, cfg, use_cache=True)
        except _GUI_CORE_ERRORS as exc:
            logger.debug("Could not evaluate fallback security status: %s", exc)
            security_payload = security.security_status(None, cfg)
        # Runner detection walks test files, so it runs here, outside the
        # state lock; lite polls never block on cold rglob walks.
        detected_cmd = self.detected_test_command(background_cold=lite)
        files_sig = self.files_signature()
        monorepo_info = self.monorepo_info(root, files_sig)

        # Build calibration + enriched profile_catalog together inside the
        # builder so shared `_status_extras` cache entries are never mutated
        # in-place across concurrent requests.
        def _build_cal_bundle() -> dict:
            cal: dict = {}
            if cfg is not None:
                try:
                    from .. import modelcard
                    cal = modelcard.calibration_map(cfg)
                    active = cfg.active_profile or ""
                    if active not in cal:
                        cal[active] = modelcard.profile_calibration(cfg)
                except _GUI_CORE_ERRORS as exc:
                    logger.debug("Could not load model calibration: %s", exc)
                    cal = {}
            # Propagate authoritative server labels/recipe recorded on a
            # saved model card into the calibration/catalog view so GUI vision
            # gating can honor a server `"vision"` label.
            try:
                raw_cards = modelcard._load_all()
            except Exception:
                raw_cards = {}
            if cfg is not None and isinstance(raw_cards, dict):
                for pname, body in (cfg.profiles or {}).items():
                    if not isinstance(body, dict):
                        continue
                    if body.get("labels") or body.get("recipe"):
                        continue
                    model = str(body.get("model")
                                or getattr(cfg, "model", "") or "")
                    base = str(body.get("base_url")
                               or getattr(cfg, "base_url", "")
                               or "").rstrip("/")
                    card = raw_cards.get(f"{base}|{model}") if model else None
                    if not isinstance(card, dict):
                        continue
                    labels = card.get("labels")
                    recipe = card.get("recipe")
                    if labels or recipe:
                        cal[pname] = dict(cal.get(pname) or {})
                        if labels:
                            cal[pname].setdefault("labels", labels)
                        if recipe:
                            cal[pname].setdefault("recipe", recipe)
                        if isinstance(card.get("vision"), bool):
                            cal[pname].setdefault("vision", card["vision"])
            det = profile_catalog(cfg, cal)
            for item in det:
                pname = item.get("name")
                if pname in cal and isinstance(cal[pname], dict):
                    cal[pname] = dict(cal[pname])
                    cal[pname]["is_hosted"] = bool(item.get("is_hosted"))
                    cal[pname]["is_image_model"] = bool(item.get("is_image_model"))
                    cal[pname]["modality"] = item.get("modality", "text")
                    for key in ("labels", "recipe", "vision"):
                        if key in item and item.get(key) is not None:
                            cal[pname][key] = item[key]
            cal_hash = hashlib.sha256(
                json.dumps(cal, sort_keys=True, default=str).encode("utf-8")
            ).hexdigest()[:16]
            return {"calibration": cal, "details": det, "cal_hash": cal_hash}

        cal_bundle = (
            _cached_status_extra(("cal_bundle",) + extras_key, _build_cal_bundle)
            if lite else _build_cal_bundle()
        )
        calibration = (
            {k: (dict(v) if isinstance(v, dict) else v)
             for k, v in cal_bundle["calibration"].items()}
            if not lite else {}
        )
        details = [dict(d) for d in cal_bundle["details"]]
        cal_hash = cal_bundle["cal_hash"]
        from . import settings_api as _sapi
        profile_prefs = _sapi.read_profile_prefs()
        profile_org = _sapi.organize_profiles(details, profile_prefs)
        details = (
            profile_org["groups"]["local"]
            + profile_org["groups"]["hosted"]
            + profile_org["groups"]["image"]
        )

        recent = (list(_cached_status_extra(("recent",) + extras_key,
                                            load_recent))
                  if lite else load_recent())
        snapshots = [p.name for p in (self.list_backups_cached(root)[:8]
                                      if root else [])]
        needs_setup = not USER_CONFIG.exists()
        engine_payload = self.engine(lite=lite)
        # Resolving "auto", ThinkingSpec, personas, and update opt-out may
        # read disk: run them completely outside `self.lock`.
        try:
            resolved_mode = (config_mod.resolve_execution_mode(cfg)
                             if cfg is not None else "two_phase")
        except (AttributeError, TypeError, ValueError, RuntimeError) as exc:
            logger.debug("Could not resolve execution mode: %s", exc)
            resolved_mode = "two_phase"
        try:
            thinking_fields = thinking_status_fields(cfg)
        except _GUI_CORE_ERRORS as exc:
            logger.debug("Could not resolve thinking status: %s", exc)
            thinking_fields = thinking_status_fields(None)
        persona_fields = self._persona_state_fields(
            cfg, lang, include_packs=not lite)
        check_updates = update_mod.updates_enabled(cfg)
        # WP-9902 live running token/USD telemetry computed OUTSIDE the state
        # lock (ledger/client reads must never block or deadlock state ops).
        try:
            from . import jobs as _jobs_mod
            live_tel = _jobs_mod.live_telemetry_snapshot(
                self, getattr(self, "job", None))
        except Exception:
            live_tel = {
                "running": bool(getattr(self, "job", None) is not None
                                and getattr(getattr(self, "job", None), "active", False)),
                "tokens": {"input": 0, "cached": 0, "output": 0,
                           "reasoning": 0, "total": 0},
                "subagent_tokens": {"input": 0, "cached": 0, "output": 0,
                                    "reasoning": 0, "total": 0},
                "cost_usd": 0.0, "subagent_cost_usd": 0.0,
                "inclusive_cost_usd": 0.0, "cap_usd": None,
                "remaining_usd": None,
                "turn": {"tokens_in": 0, "tokens_out": 0, "cost_usd": 0.0},
            }
        with self.lock:
            meta = self.index_meta
            indexed = idx is not None or meta["indexed"]
            job = self.job if self.job is not None and self.job.active else None
            if client is None and self.job is not None \
                    and self.job.client is not None:
                # The scratchpad Ask answers on its own throwaway client
                # (no project, so STATE.client stays None); the panel keeps
                # showing that client's last-call numbers after the job.
                client = self.job.client
            stats = dict(getattr(client, "stats", None) or {}) if client is not None else {}
            # Live telemetry for the footer: the worker client's snapshot,
            # overridden by the specialist's own last-call numbers while a
            # specialist holds the card (the shared ledger keeps the session
            # totals identical either way).
            telemetry: dict = {}
            if client is not None and hasattr(client, "telemetry"):
                try:
                    telemetry = client.telemetry()
                except (AttributeError, TypeError, ValueError, RuntimeError) as exc:
                    logger.debug("Could not read client telemetry: %s", exc)
                    telemetry = {}
                telemetry.setdefault(
                    "cache_write_tokens",
                    int(stats.get("cache_write_tokens", 0) or 0),
                )
                spec_name = str((self.specialist or {}).get("profile") or "")
                spec = None
                if cfg is not None and spec_name:
                    spec = (cfg.__dict__.get("_specialist_clients") or {}) \
                        .get(spec_name)
                if spec is not None and hasattr(spec, "telemetry"):
                    try:
                        st = spec.telemetry()
                        for k in ("last_prompt_tokens",
                                  "last_completion_tokens", "last_elapsed_s",
                                  "last_tok_per_s", "ttft_s",
                                  "prefill_tok_per_sec", "decode_tok_per_sec",
                                  "last_reasoning_tokens", "context_tokens",
                                  "context_utilization_pct",
                                  "active_model_role"):
                            if k in st:
                                telemetry[k] = st[k]
                    except (AttributeError, TypeError, ValueError) as exc:
                        logger.debug("Could not merge telemetry status: %s", exc)
                        pass
            cached_usage_report = self._usage_report
            active_rec = self.threads.get(self.thread_id) or {}
            expected_sid = str(active_rec.get("session_store_id")
                               or self.session_id or "")
            if cached_usage_report is not None and (
                    self._usage_report_session_id != expected_sid
                    or self._usage_report_root != (str(self.root) if self.root else "")):
                cached_usage_report = None
            if cached_usage_report is not None and self._usage_report_root_task_id:
                query = ((cached_usage_report.get("identity") or {}).get("query") or {})
                if str(query.get("root_task_id") or "") != self._usage_report_root_task_id:
                    cached_usage_report = None
            cost_fields = cost_state_fields(
                client, cached_report=cached_usage_report)
            profile_models = {}
            if cfg:
                for name, body in (cfg.profiles or {}).items():
                    model = body.get("model") if isinstance(body, dict) else ""
                    profile_models[name] = str(model or cfg.model or "")
            no_project = self.root is None
            if job:
                job_internal_boot = job_is_internal_boot(job, self)
                if lite:
                    tl_out = []
                    for x in job.tool_timeline[-20:]:
                        item = dict(x)
                        if isinstance(item.get("output_preview"), str) and len(item["output_preview"]) > 240:
                            item["output_preview"] = item["output_preview"][:240]
                        tl_out.append(item)
                    job_payload: dict[str, Any] | None = {
                        "id": job.id, "kind": job.kind, "title": job.title,
                        "internal_boot": job_internal_boot,
                        "started": job.started,
                        "cancelled": job.cancelled,
                        "cancelled_at": float(getattr(job, "cancelled_at", 0.0) or 0.0),
                        "stop_reason": job.stop_reason,
                        "terminal_status": getattr(job, "terminal_status", "") or "",
                        "project_root": job.project_root,
                        "live_reasoning": job.live_reasoning[-MAX_LITE_LIVE_CHARS:],
                        "live_content": job.live_content[-MAX_LITE_LIVE_CHARS:],
                        "live_tokens": job.live_tokens,
                        "live_tok_per_sec": round(job.live_tok_per_sec, 1),
                        "stream_phase": job.stream_phase,
                        "progress": (dict(job.progress)
                                     if isinstance(getattr(job, "progress", None), dict)
                                     else {}),
                        "live_updated": job.live_updated,
                        "reasoning_ms": job.reasoning_elapsed_ms,
                        "tool_timeline": tl_out,
                        "subagents": [dict(x) for x in job.subagents[-16:]],
                        "budget_mode": str(
                            getattr(job, "budget_mode", "") or status_budget_mode),
                        "budget_cap_usd": float(
                            getattr(job, "budget_cap_usd", 0.0) or 0.0),
                        "receipt_path": str(
                            getattr(job, "receipt_path", "") or ""),
                    }
                else:
                    job_payload = {
                        "id": job.id, "kind": job.kind, "title": job.title,
                        "internal_boot": job_internal_boot,
                        "started": job.started,
                        "cancelled": job.cancelled,
                        "cancelled_at": float(getattr(job, "cancelled_at", 0.0) or 0.0),
                        "stop_reason": job.stop_reason,
                        "terminal_status": getattr(job, "terminal_status", "") or "",
                        "project_root": job.project_root,
                        "live_reasoning": job.live_reasoning,
                        "live_content": job.live_content,
                        "live_tokens": job.live_tokens,
                        "live_tok_per_sec": round(job.live_tok_per_sec, 1),
                        "stream_phase": job.stream_phase,
                        "progress": (dict(job.progress)
                                     if isinstance(getattr(job, "progress", None), dict)
                                     else {}),
                        "live_updated": job.live_updated,
                        "reasoning_text": job.reasoning_text,
                        "reasoning_ms": job.reasoning_elapsed_ms,
                        "tool_timeline": [dict(x) for x in job.tool_timeline[-80:]],
                        "subagents": [dict(x) for x in job.subagents[-32:]],
                        "budget_mode": str(
                            getattr(job, "budget_mode", "") or status_budget_mode),
                        "budget_cap_usd": float(
                            getattr(job, "budget_cap_usd", 0.0) or 0.0),
                        "receipt_path": str(
                            getattr(job, "receipt_path", "") or ""),
                    }
            else:
                job_payload = None
            if isinstance(job_payload, dict):
                job_payload["live_telemetry"] = live_tel
            out = {
                "session_id": self.session_id,
                "root": str(self.root) if self.root else "",
                "project_detection": (
                    dict(getattr(self, "project_detection", {}))
                    if isinstance(getattr(self, "project_detection", None),
                                  dict) else {}),
                "project_opening": project_opening,
                "project_open": project_open,
                "profile": cfg.active_profile if cfg else "",
                "profiles": sorted(cfg.profiles) if cfg else [],
                "profile_models": profile_models,
                # Rich per-profile view (badges, model, tier, specialties)
                # for the no-project topbar and profile lists. The plain
                # `profiles` names stay for older clients.
                "profile_details": details,
                "profile_groups": profile_org["group_names"],
                "profile_prefs": {
                    "sort": profile_org["sort"],
                    "orders": profile_org["orders"],
                    "recently_used": profile_org["recently_used"],
                },
                "profile_tiers": {p["name"]: p["tier"] for p in details},
                "workspace_label": ("Workspace: Scratchpad (no project open)"
                                    if no_project else f"Workspace: {self.root}"),
                "scratchpad": no_project,
                "suggested_new_project": ("" if not no_project else str(
                    Path.home() / "pedacito-projects" / "my-project")),
                "default_profile": cfg.default_profile if cfg else "",
                "profile_request": self.profile_request,
                # scout/architect split: the gather-phase scout
                # profile as the topbar badge should show it -- "" when unset,
                # when it names no real profile, or when it equals the active
                # profile (the architect then already runs gather itself).
                "scout_profile": (cfg.scout_profile
                                  if cfg and cfg.scout_profile
                                  and cfg.scout_profile in (cfg.profiles or {})
                                  and cfg.scout_profile != cfg.active_profile
                                  else ""),
                # Split-stage hybrid routing: the Options bar's Architect
                # toggle + selector read these (the model itself rides in
                # profile_models, like every other profile's model).
                "hybrid_routing": bool(cfg.hybrid_routing) if cfg else False,
                "architect_provider": (cfg.architect_provider if cfg else ""),
                "architect_model": (cfg.architect_model if cfg else ""),
                "model": cfg.model if cfg else "",
                "base_url": cfg.base_url if cfg else "",
                "review_default": bool(cfg.review) if cfg else True,
                "has_index": indexed,
                "indexed": indexed,
                "index_files": (_index_file_count(idx, meta["files"])
                                if idx is not None else meta["files"]),
                "index_chunks": (_index_chunk_count(idx, meta["chunks"])
                                 if idx is not None else meta["chunks"]),
                "index_time": meta["time"],
                "files_sig": files_sig,
                "monorepo": monorepo_info,
                "monorepo_packages": list(monorepo_info.get("packages") or []),
                "job": job_payload,
                # W089: canonical last-run outcome persisted after `job_payload`
                # empties -- the top bar, activity pane, tab badge and hidden-tab
                # notification read these on every /api/state poll (full + lite).
                "terminal_status": self.last_job_terminal_status,
                "last_job_done": self.last_job_done,
                # Explicit-resume gate: opening/reopening the GUI only shows
                # this descriptor; it never auto-restarts a run.
                "resume_requires_explicit_action": True,
                "resumable_run": self.resumable_run_state(),
                # WP-9208-B2: strict vs advisory budget mode + last receipt.
                "budget_mode": status_budget_mode,
                "budget_cap_usd": (
                    max(0.0, float(getattr(cfg, "max_cost", 0.0) or 0.0))
                    if cfg is not None else 0.0),
                "strict_cost_budget": (
                    bool(getattr(cfg, "strict_cost_budget", False))
                    if cfg is not None else False),
                "last_receipt_path": str(
                    getattr(self, "last_receipt_path", "") or ""),
                # Live LLM heartbeat ({provider, model, phase, started} while
                # a request is in flight, else {}): the pulsing indicator.
                "llm_call": dict(self.llm_call),
                # Active rate-limit countdown (WP-9105 5C): reload/tab-switch
                # hydration for RateLimitCard. None while no call is parked.
                "rate_limit": (dict(rate_limit) if rate_limit else None),
                # The last completed New project: the page's fallback hook
                # for adopting the workspace when the SSE end event was missed.
                "new_project_root": self.new_project_root,
                "error": self.error,
                "note": self.note,
                "model_checked": self.model_checked,
                "model_status": self.model_status,
                "model_ok": self.model_ok,
                "review": self.review_meta_brief(),
                "question": bool(self.question_mid),
                # live permission broker: the modal's payload (or null)
                "pending_permission": (dict(self.pending_permission)
                                        if self.pending_permission else None),
                # tab bar + sidebar: this tab's badge and every open tab
                "attention_state": self.attention_state(),
                "gui_sessions": REGISTRY.list_summaries(),
                # GPU lease wait-state telemetry + per-session override (WP-5403)
                "lease_wait": lease_wait,
                "prompt_queue": self.list_prompt_queue(),
                "model_override": self.model_override,
                "recent": recent,
                # the chat thread currently open, plus the project's history
                # (see `_load_threads`), so the page can offer "switch back"
                "active_thread_id": self.thread_id,
                "active_thread_store_id": (
                    (self.threads.get(self.thread_id) or {}).get(
                        "session_store_id") or ""),
                "active_thread_store_branch": (
                    (self.threads.get(self.thread_id) or {}).get(
                        "session_store_branch") or ""),
                "thread_title": (self.threads.get(self.thread_id) or {}).get(
                    "title") or default_thread_title(),
                "thread_title_custom": bool((self.threads.get(self.thread_id) or
                                             {}).get("title_custom")),
                "threads": self._threads_summary_locked(),
                "needs_setup": needs_setup,
                "context_tokens": cfg.context_tokens if cfg else 0,
                "context_origin": (cfg.sources.get("context_tokens", "default")
                                   if cfg else ""),
                # Auto-tune data for the model card: the resolved timeout and
                # the per-field provenance, shown in the existing chip title.
                "auto_tune": bool(getattr(cfg, "auto_tune", False))
                if cfg else False,
                "timeout": float(getattr(cfg, "timeout", 0) or 0)
                if cfg else 0.0,
                "tuning_sources": {
                    key: (cfg.sources.get(key, "default") if cfg else "")
                    for key in ("context_tokens", "max_gathered_chars",
                                "flat_map_token_budget", "timeout",
                                "max_concurrency")},
                "json_mode": cfg.json_mode if cfg else "",
                "gui_theme": theme,
                "gui_high_contrast": high_contrast,
                "language": lang,
                "llm_reply_language": (
                    str(getattr(cfg, "llm_reply_language", "match_ui")
                        or "match_ui")
                    if cfg else "match_ui"),
                **thinking_fields,
                "model_class": (config_mod.capability_profile(cfg)
                                if cfg else ""),
                "execution_mode": (str(getattr(cfg, "execution_mode",
                                               "two_phase") or "two_phase")
                                   if cfg else "two_phase"),
                "permission_mode": (str(getattr(cfg, "permission_mode", "ask")
                                         or "ask") if cfg else "ask"),
                "resolved_execution_mode": resolved_mode,
                "max_concurrency": (int(getattr(cfg, "max_concurrency", 0) or 0)
                                    if cfg else 0),
                "auto_evict_servers": (bool(cfg.auto_evict_servers)
                                       if cfg else True),
                "allow_steering": bool(cfg.allow_steering) if cfg else False,
                # Non-blocking security banner: unacknowledged secrets and
                # unignored .env files, masked and fingerprint-only.
                "security": security_payload,
                # Context-aware auto-update: the check's notice (or null),
                # the live upgrade run, and the effective opt-out state.
                "update": dict(self.update) if self.update else None,
                "update_run": dict(self.update_run),
                "check_for_updates": check_updates,
                "show_update_reminder": (
                    bool(getattr(cfg, "show_update_reminder", True))
                    if cfg else True),
                **persona_fields,
                # specialist routing (#50): the topbar toggle's state
                "auto_route_specialties": (bool(cfg.auto_route_specialties)
                                           if cfg else False),
                "allow_subagents": (bool(getattr(cfg, "allow_subagents", False))
                                    if cfg else False),
                "critic_pass": (bool(getattr(cfg, "critic_pass", False))
                                if cfg else False),
                "critic_profile": (str(getattr(cfg, "critic_profile", "") or "")
                                   if cfg else ""),
                # Post-edit verify: auto_verify is a COMMAND string, so the
                # topbar checkbox is on exactly when it is non-empty. The
                # detected command feeds the tooltip and the enable-assist.
                "auto_verify": (str(getattr(cfg, "auto_verify", "") or "")
                                if cfg else ""),
                "detected_test_command": detected_cmd,
                "usage": {
                    "calls": stats.get("calls", 0),
                    "tokens_in": stats.get("prompt_tokens", 0),
                    "tokens_out": stats.get("completion_tokens", 0),
                    "cache_write_tokens": stats.get("cache_write_tokens", 0),
                    "cache_hit": cache_hit_ratio(stats) if stats else 0.0,
                    "cost": stats.get("cost", 0.0),
                    "seconds": stats.get("seconds", 0.0),
                },
                # telemetry footer + drawer, calibration badges, and the
                # planner profile the topbar's orchestrator badge names
                "telemetry": telemetry,
                # WP-9902 stable additive live running tokens/USD contract
                # (own + inclusive subagent spend + strict-cap headroom).
                "live_telemetry": live_tel,
                # hosted cost pill (WP-8006): warm/cold cache TTL plus live
                # session/subagent dollar spend, all in-memory.
                "cache_ttl": cost_fields["cache_ttl"],
                "session_cost_usd": cost_fields["session_cost_usd"],
                "subagent_cost_usd": cost_fields["subagent_cost_usd"],
                "session_cost_display": cost_fields["session_cost_display"],
                "subagent_cost_display": cost_fields["subagent_cost_display"],
                # Cached WP-9619 projection: no ledger I/O occurs on this poll.
                # Full attempt rows/adjustments require the authorized detail
                # or export endpoint (optionally ?refresh=1).
                "usage_evidence": cost_fields["usage_evidence"],
                "usage_evidence_error": str(self._usage_report_error or ""),
                "folds": self.folds,
                "planner_profile": (str((getattr(cfg, "roles", None) or {})
                                        .get("planner") or "")
                                    if cfg else ""),
                "snapshots": snapshots,
                "plan_file": (cfg.auto_plan_file if cfg else "PLAN.md"),
                "plan_issues": list(self.plan_issues),
                # The live permission queue: how many requests are waiting behind
                # the oldest modal ("1 of N pending").
                "pending_permission_count": len(self._perm_slots),
                "last_auto": dict(self.last_auto),
                # E-03: the last turn's failure ledger (null after a clean run),
                # so the page can surface a "why did that fail?" follow-up hint.
                "last_turn_failure": (dict(self.last_turn_failure)
                                       if self.last_turn_failure else None),
                "engine": engine_payload,
            }
            if lite:
                out["calibration_hash"] = cal_hash
            else:
                out["profile_catalog"] = {p["name"]: p for p in details}
                out["calibration"] = calibration
            return out

    def _persona_state_fields(self, cfg, lang: str, *,
                              include_packs: bool = True) -> dict:
        from .. import personas as personas_mod

        pack_id = personas_mod.effective_pack_id(cfg) if cfg else "default"
        packs, packs_hash = _cached_persona_packs(lang)
        labels = _cached_persona_labels(cfg, pack_id, lang)
        out: dict[str, Any] = {
            "persona_pack": pack_id,
            "persona_packs_hash": packs_hash,
            "persona_labels": labels,
            "picard_mode": (
                bool(getattr(cfg, "picard_mode", False) or pack_id == "the_captain")
                if cfg else False
            ),
        }
        if include_packs:
            out["persona_packs"] = packs
        return out

    def review_meta_brief(self) -> dict | None:
        """The staged review as `/api/state` reports it: enough for the page
        (and a polling client) to show the review panel and its per-file diff
        payload without a second round trip. `/api/review/file` carries the
        row-level rows; the brief carries the per-file summary."""
        rv = self.review
        if rv is None:
            return None
        return {"id": rv.id, "review_id": rv.review_id,
                "pending": not rv.outcome, "outcome": rv.outcome,
                "task": rv.task, "partial_ok": rv.partial_ok,
                "clause_texts": rv.clause_texts, "unaccepted": rv.unaccepted,
                "accepted_hunks": dict(getattr(rv, "accepted_hunks", {}) or {}),
                "files": [{"rel": d.rel, "added": d.added, "removed": d.removed,
                           "source": d.removed_source,
                           "edited": d.rel in rv.edits,
                           "clauses": list(getattr(d, "clauses", ())),
                           "hunks": pack_hunks(getattr(d, "hunks", ())),
                           "accepted_hunks": (
                               list(d.hunk_selection)
                               if getattr(d, "hunk_selection", None) is not None
                               else None)}
                          for d in rv.diffs]}


class SessionRegistry:
    """Registry of per-session GUI `State` instances, keyed by `session_id`."""

    def __init__(self, default_id: str = DEFAULT_SESSION_ID) -> None:
        self._lock = threading.RLock()
        self._default_id = str(default_id or DEFAULT_SESSION_ID)
        default_state = State(
            session_id=self._default_id,
            load_global_threads=False,
        )
        default_state._deferred_global_threads = True
        self._states: dict[str, State] = {
            self._default_id: default_state
        }
        # The server-side "active tab" pointer: `POST /api/gui/sessions/new`
        # (activate: true) switches it; /api/gui/sessions reports it.
        self._active_id = self._default_id
        # WP-91103A: manual tab order + the ids the user closed but the
        # registry must keep routable (`default()`/`get()` stay authoritative
        # fallbacks even while the default tab is hidden from the tab bar).
        self._order: list[str] = self._seed_order()
        self._hidden: set[str] = set()

    def _seed_order(self) -> list[str]:
        """The persisted order restricted to ids this registry owns."""
        order = [self._default_id]
        for sid in load_tab_order():
            if sid in self._states and sid not in order:
                order.append(sid)
        return order

    @property
    def default_id(self) -> str:
        return self._default_id

    def tab_order(self) -> list[str]:
        """The visible tab ids in the user's manual order.

        Closed (hidden) ids never appear. The registry always exposes at least
        one tab: when every tab was closed the default reveals itself again, so
        `list_summaries()` and the tab bar are never empty.
        """
        with self._lock:
            known: list[str] = []
            for sid in self._order:
                if sid in self._states and sid not in self._hidden \
                        and sid not in known:
                    known.append(sid)
            for sid in sorted(self._states):
                if sid not in known and sid not in self._hidden:
                    known.append(sid)
            if not known:
                known = [self._default_id]
                self._hidden.discard(self._default_id)
            self._order = known
            return list(known)

    def _visible_ids_locked(self) -> list[str]:
        """Ids currently visible, without the "never empty" fallback."""
        return [sid for sid in self._order
                if sid in self._states and sid not in self._hidden]

    def reorder(self, ids: Any) -> list[str]:
        """Apply a user-supplied tab order (WP-91103A).

        Unknown ids are ignored and known ids missing from ``ids`` are
        appended in their previous relative order, so the tab bar never loses
        a session.
        """
        with self._lock:
            visible = [sid for sid in self.tab_order()]
            known = set(visible)
            wanted: list[str] = []
            seen: set[str] = set()
            for raw in (ids if isinstance(ids, (list, tuple)) else []):
                sid = str(raw or "").strip()
                if sid and sid in known and sid not in seen:
                    seen.add(sid)
                    wanted.append(sid)
            for sid in visible:
                if sid not in seen:
                    seen.add(sid)
                    wanted.append(sid)
            self._order = wanted
        save_tab_order(self._order)
        return list(self._order)


    def active_id(self) -> str:
        """The currently active GUI tab's session id (defaults to the default)."""
        with self._lock:
            return self._active_id

    def activate(self, session_id: str) -> str:
        """Point the active tab at `session_id` (a known tab) atomically."""
        sid = str(session_id or "").strip()
        with self._lock:
            if sid and sid in self._states:
                self._active_id = sid
                return sid
            return self._active_id

    def default(self) -> State:
        with self._lock:
            st = self._states.get(self._default_id)
            if st is None:
                st = State(session_id=self._default_id)
                self._states[self._default_id] = st
            return st

    def get(
        self, session_id: str | None = None, *, create: bool = False
    ) -> State | None:
        sid = str(session_id or "").strip()
        if not sid:
            return self.default()
        with self._lock:
            st = self._states.get(sid)
            if st is None and create:
                st = State(
                    session_id=sid,
                    load_global_threads=(sid == self._default_id),
                )
                self._states[sid] = st
            return st

    def get_or_create(self, session_id: str) -> State:
        st = self.get(session_id, create=True)
        assert st is not None
        return st

    def resolve(self, session_id: str | None = None) -> State:
        """Resolve explicit `session_id`, else active `SessionContext`, else
        the default GUI session."""
        if session_id:
            st = self.get(session_id, create=False)
            return st if st is not None else self.default()
        sess = session_ctx.current_session()
        # WP-91103B Defect 3: a child subagent worker runs inside a
        # `SessionContext(mode="subagent")`. Any `STATE` proxy access made
        # from inside that window used to auto-create a registry State for
        # the child's session id, and `list_summaries()` then projected it as
        # a stray top-level GUI tab. Subagent scopes resolve to the parent
        # (default) tab instead; children stay nested in the sidebar/cards.
        if sess is not None and sess.session_id \
                and str(getattr(sess, "mode", "") or "") != "subagent":
            return self.get_or_create(sess.session_id)
        return self.default()

    def remove(self, session_id: str) -> State | None:
        sid = str(session_id or "").strip()
        if not sid or sid == self._default_id:
            return None
        with self._lock:
            st = self._states.pop(sid, None)
            if sid in self._order:
                self._order = [s for s in self._order if s != sid]
            self._hidden.discard(sid)
            if sid == self._active_id:
                self._active_id = self._default_id
        if st is not None:
            st.deny_all_permissions("session removed")
            st.bus.close()
        return st

    def close_tab(self, session_id: str, *, replace: bool = False) -> dict:
        """Close one GUI tab, including the default/first one (WP-91103A).

        Without ``replace`` the historical contract holds (the default tab is
        refused and the caller answers 400). With ``replace`` every tab is
        closable; when the close would leave no visible tab, the default is
        reseeded as a fresh EMPTY tab and activated, so the shell is never
        left without a tab. Returns a dict describing the outcome; `error`
        is ``(http_status, detail)`` when nothing was closed.
        """
        sid = str(session_id or "").strip()
        if not sid:
            return {"ok": False, "error": (400, "A session_id is required.")}
        if sid == self._default_id and not replace:
            return {"ok": False,
                    "error": (400, "The default session cannot be closed.")}
        if self.get(sid, create=False) is None:
            return {"ok": False, "error": (404, f"unknown session {sid!r}")}
        if sid != self._default_id:
            # Stop the closed tab's run FIRST (its `use_session` scope resolves
            # the tab through this registry and would recreate a removed
            # state), then drop it from the registry.
            self._audit_closed_tab(sid)
            self.remove(sid)
        else:
            # The default tab stays routable (`default()` is the fallback for
            # every unresolved request) but drops out of the tab bar.
            with self._lock:
                self._hidden.add(sid)
                if sid == self._active_id:
                    self._active_id = self._default_id
        with self._lock:
            visible = self._visible_ids_locked()
        fresh_id = ""
        if not visible:
            fresh_id = self._reseed_fresh_default()
        remaining = self.tab_order()
        if self._active_id not in remaining:
            self.activate(remaining[0] if remaining else self._default_id)
        save_tab_order(remaining)
        return {"ok": True, "error": None, "fresh": bool(fresh_id),
                "fresh_session_id": fresh_id,
                "active_session_id": self.active_id(),
                "tab_order": remaining}

    def _audit_closed_tab(self, sid: str) -> None:
        """Stop any run the closed tab owned (best effort, never raises)."""
        try:
            from . import jobs as _jobs_mod
            with session_ctx.use_session(session_ctx.SessionContext(
                    session_id=sid)):
                _jobs_mod.stop_job()
            _jobs_mod.cancel_parked_rate_limit(sid)
        except Exception:
            logger.debug("Could not stop the closed tab %s", sid,
                         exc_info=True)

    def _reseed_fresh_default(self) -> str:
        """Rebuild the default tab as a fresh, empty, visible, active tab.

        Closing the last remaining tab must never orphan the shell, and the
        replacement has to be EMPTY: a reused thread/messages list would look
        like the closed conversation came back. WP-91103B Defect 1: the
        replacement also stays INSIDE the currently open project -- root,
        config/profile and the project's saved threads are inherited from the
        closing tab (a fresh empty active thread, never the closed
        conversation), and the live SSE bus is transferred instead of closed
        so a browser that is still listening keeps its stream alive instead
        of freezing on a dead/closed bus.
        """
        with self._lock:
            old = self._states.get(self._default_id)
            self._hidden.discard(self._default_id)
        old_root: Path | None = None
        old_cfg = None
        old_profile_req = ""
        old_thinking = None
        old_bus = None
        if old is not None:
            try:
                with old.lock:
                    old_root = old.root
                    old_cfg = old.cfg
                    old_profile_req = str(old.profile_request or "")
                    old_thinking = old.thinking_override
                    old_bus = old.bus
            except Exception:
                pass
            try:
                old.deny_all_permissions("session closed")
            except Exception:
                pass
            self._audit_closed_tab(self._default_id)
        fresh = State(session_id=self._default_id,
                      load_global_threads=False)
        # WP-91103B Defect 1: the browser may still hold an EventSource on
        # the old bus; closing it would strand that stream (`while not
        # bus.closed` exits and the socket only recovers after a reconnect
        # race). Move the live bus onto the fresh State so existing
        # subscribers keep receiving the new tab's events seamlessly.
        if old_bus is not None and not old_bus.closed:
            try:
                fresh.bus = old_bus
            except Exception:
                pass
        if old_root is not None:
            # Inherit the project context (root/config/profile) exactly like
            # `create_session` does for a `+ New Tab`, then start a fresh
            # EMPTY active thread inside it.
            fresh.root = old_root
            try:
                fresh._load_threads(start_fresh=True)
                fresh._deferred_global_threads = False
            except Exception:
                logger.debug("Reseeded default tab could not load threads",
                             exc_info=True)
            fresh.profile_request = old_profile_req
            if old_cfg is not None:
                try:
                    fresh.cfg = session_ctx.clone_config(old_cfg)
                    fresh.thinking_override = old_thinking
                except Exception:
                    pass
            else:
                fresh.profile_request = old_profile_req
            try:
                fresh.index_meta = detect_index_meta(old_root)
                fresh.args = args_for(str(old_root),
                                      fresh.profile_request or None)
            except Exception:
                logger.debug("Reseeded default tab could not read index meta",
                             exc_info=True)
        else:
            fresh._deferred_global_threads = True
        with self._lock:
            self._states[self._default_id] = fresh
            self._active_id = self._default_id
            self._order = [self._default_id] + [
                s for s in self._order if s != self._default_id]
        return self._default_id

    def list_ids(self) -> list[str]:
        with self._lock:
            return sorted(self._states)

    def create_session(
        self,
        *,
        session_id: str = "",
        root: Path | None = None,
        profile: str = "",
        title: str = "",
        activate: bool = True,
    ) -> State:
        """Open a new GUI tab. Unless given explicitly, the project root,
        config clone and profile are inherited from the active/default tab, and
        any existing on-disk index is loaded into an isolated ``Index`` (never
        shared across tabs)."""
        sid = str(session_id or "").strip() or f"gui-{uuid.uuid4().hex[:12]}"
        with self._lock:
            if sid in self._states:
                raise ValueError(f"session {sid!r} already exists")
        base = self.resolve()
        with base.lock:
            base_root, base_cfg = base.root, base.cfg
            base_client = base.client
            base_profile_req = base.profile_request
            base_thinking_override = base.thinking_override
        profile = str(profile or "").strip()
        st = State(session_id=sid, load_global_threads=False)
        st.title = str(title or "").strip()
        if root is not None:
            st.root = Path(root)
        else:
            st.root = base_root
        if st.root is not None:
            # GUI-03 + Bug #7: a `+ New Tab` on a project loads its saved
            # threads for sidebar history/switching, then opens a fresh empty
            # active thread so Tab 2 never copies or overwrites Tab 1's chat.
            st._load_threads(start_fresh=True)
        if profile:
            # B14: honour the requested profile. Validate it against the base
            # tab's profile table, then load that profile's FULL config
            # (model/base_url/...) into an isolated clone -- never merely rename
            # `active_profile` on a clone of the current tab's config, which
            # left the new tab still bound to the current model.
            if base_cfg is None or profile not in (base_cfg.profiles or {}):
                raise ValueError(f"no profile named {profile!r}")
            try:
                cfg = config_mod.load(
                    root=st.root, profile=profile or None,
                    require_hardware=False, warn_budgets=False,
                    upgrade_user_config=False)
            except (config_mod.ConfigError, OSError) as exc:
                raise ValueError(f"no profile named {profile!r}") from exc
            st.cfg = session_ctx.clone_config(cfg)
            st.thinking_override = None
        elif base_cfg is not None:
            st.cfg = session_ctx.clone_config(base_cfg)
            st.thinking_override = base_thinking_override
        st.profile_request = str(
            profile or (base_profile_req if root is None else ""))
        if st.root is not None:
            st.index_meta = detect_index_meta(st.root)
            st.args = args_for(str(st.root), st.profile_request or None)
            has_idx = bool(st.index_meta.get("indexed"))
            if has_idx and st.cfg is None:
                try:
                    st.cfg = config_mod.load(
                        root=st.root,
                        profile=st.profile_request or None,
                        require_hardware=False,
                        warn_budgets=False,
                        upgrade_user_config=False,
                    )
                except (config_mod.ConfigError, OSError) as exc:
                    logger.debug("Could not load config for session %s: %s",
                                 sid, exc)
            if st.cfg is not None and (
                has_idx or (root is None and base_client is not None)
            ):
                if base_client is not None and root is None:
                    try:
                        st.client = type(base_client)(st.cfg)
                    except (TypeError, RuntimeError, AttributeError):
                        st.client = copy.copy(base_client)
                        try:
                            st.client.cfg = st.cfg
                        except (AttributeError, TypeError):
                            pass
                else:
                    try:
                        from ..llm import LLMClient
                        st.client = LLMClient(st.cfg)
                    except _GUI_CORE_ERRORS as exc:
                        logger.debug("Could not build client for session %s: %s",
                                     sid, exc)
            if has_idx:
                # Avoid synchronous full `Index.load()` on the HTTP handler
                # thread; warm the isolated Index/Agent in the background and
                # resolve on demand if `.idx` or `.agent` is read earlier.
                ev = threading.Event()
                st._lazy_index_pending = True
                st._lazy_index_event = ev

                def _bg_load_session_index(target: State = st,
                                           done_ev: threading.Event = ev) -> None:
                    try:
                        # Never hold `_lazy_index_lock` across the load or
                        # across `target.lock`/`apply_index`: the HTTP side
                        # takes `target.lock`, then resolves `.idx` which
                        # takes `_lazy_index_lock` briefly. Holding either
                        # lock across the other inverts that order.
                        with target._lazy_index_lock:
                            if not target._lazy_index_pending:
                                return
                        with target.lock:
                            root = target.root
                            client = target.client
                            cfg = target.cfg
                        from .. import index as index_mod
                        loaded_idx = None
                        if root is not None:
                            try:
                                loaded_idx = index_mod.Index.load(root)
                            except _GUI_CORE_ERRORS as exc:
                                logger.debug(
                                    "Could not auto-load index for session %s: %s",
                                    target.session_id, exc)
                        new_agent = None
                        if loaded_idx is not None and client is not None and cfg is not None:
                            try:
                                from ..agent import Agent
                                new_agent = Agent(loaded_idx, client, cfg)
                            except _GUI_CORE_ERRORS as exc:
                                logger.debug(
                                    "Could not build agent for session %s: %s",
                                    target.session_id, exc)
                        with target.lock:
                            if target._idx is None and loaded_idx is not None:
                                target._idx = loaded_idx
                            if target._agent is None and new_agent is not None:
                                target._agent = new_agent
                            target._lazy_index_pending = False
                        if loaded_idx is not None:
                            target.apply_index(loaded_idx)
                    finally:
                        with target.lock:
                            target._lazy_index_pending = False
                        done_ev.set()

                threading.Thread(
                    target=_bg_load_session_index,
                    daemon=True,
                    name=f"pedacito-tab-idx-{sid[:12]}",
                ).start()
        with self._lock:
            if sid in self._states:
                st.bus.close()
                raise ValueError(f"session {sid!r} already exists")
            self._states[sid] = st
            self._hidden.discard(sid)
            if sid not in self._order:
                # WP-91103A: a new tab appends at the END of the user's order.
                self._order.append(sid)
            if activate:
                self._active_id = sid
            order = list(self._order)
        save_tab_order(order)
        return st

    def list_summaries(self) -> list[dict[str, Any]]:
        """Lightweight per-tab rows for the tab bar and sidebar. Reads only
        in-memory state: no disk or SQLite I/O, so `/api/state?lite=1` stays
        fast. Rows follow the persisted tab order and skip closed tabs."""
        ordered = self.tab_order()
        with self._lock:
            states = [self._states[sid] for sid in ordered
                      if sid in self._states]
        rows: list[dict[str, Any]] = []
        for st in states:
            cfg = st.cfg if st.cfg is not None else st._global_cfg
            thread = st.threads.get(st.thread_id) or {}
            pending = st.pending_permission is not None
            lease_info = st.lease_wait_state()
            lease_wait = lease_info.to_dict() if lease_info is not None else False
            attn = st.attention_state()
            live_st = st.live_session_status()
            tab_status = live_st or normalize_session_status(attn)
            rows.append({
                "session_id": st.session_id,
                "title": st.title or str(thread.get("title") or "") or st.session_id,
                "root": str(st.root) if st.root is not None else "",
                "profile": str(getattr(cfg, "active_profile", "") or "") if cfg else "",
                "model": str(getattr(cfg, "model", "") or "") if cfg else "",
                "attention_state": attn,
                "status": tab_status,
                "has_pending_permission": pending,
                "queue_len": len(getattr(st, "prompt_queue", ()) or ()),
                "lease_wait": lease_wait,
                "updated_at": float(st.updated_at or 0.0),
            })
        return rows

    def live_status_for_session(self, session_store_id: str) -> str:
        """Return the live status for a ``SessionStore`` session id if any open
        GUI tab currently owns and runs/waits on it (or runs it as an active
        subagent), else ``''``."""
        sid = str(session_store_id or "").strip()
        if not sid:
            return ""
        with self._lock:
            states = list(self._states.values())
        for st in states:
            threads = st.threads
            rec = threads.get(st.thread_id) if isinstance(threads, dict) else None
            owned = (
                str(rec.get("session_store_id") or "")
                if isinstance(rec, dict)
                else ""
            )
            if owned == sid:
                live = st.live_session_status()
                if live:
                    return live
        for st in states:
            job = st.job
            if job is None or not job.active:
                continue
            try:
                subagents = list(job.subagents or ())
            except Exception:
                subagents = []
            for sa in subagents:
                if not isinstance(sa, dict):
                    continue
                if str(sa.get("session_id") or "").strip() != sid:
                    continue
                sa_st = str(sa.get("status") or "").strip().lower()
                if sa_st in _ACTIVE_SUBAGENT_STATUSES or sa.get("ok") is None:
                    return "running"
        return ""


class StateProxy:
    """Backwards-compatible proxy for `STATE` backed by `SessionRegistry`.

    Resolves `current_session()`'s GUI `State` first and falls back to the
    default GUI session. Using `__slots__` lets `vars(STATE)`,
    `pytest.monkeypatch.setattr(core.STATE, ...)`, and `core.STATE.__init__()`
    operate transparently on the resolved `State`.
    """

    __slots__ = ("_registry",)

    def __init__(self, registry: SessionRegistry | None = None) -> None:
        if registry is not None:
            object.__setattr__(self, "_registry", registry)
            return
        state = self._resolve()
        sid = getattr(state, "session_id", DEFAULT_SESSION_ID)
        state.__init__(session_id=sid)

    def _resolve(self) -> State:
        return object.__getattribute__(self, "_registry").resolve()

    def __getattr__(self, name: str):
        return getattr(self._resolve(), name)

    def __setattr__(self, name: str, value) -> None:
        setattr(self._resolve(), name, value)

    def __delattr__(self, name: str) -> None:
        delattr(self._resolve(), name)

    def __repr__(self) -> str:
        return f"<StateProxy session_id={self._resolve().session_id!r}>"


REGISTRY = SessionRegistry()
STATE = StateProxy(REGISTRY)


def delete_store_session_and_reconcile(root, sid: str) -> tuple[bool, list[str]]:
    """Delete a ``SessionStore`` session and reconcile linked GUI state.

    Marks ``(root, sid)`` deleted, serializes behind active mirrors on all
    ``State`` instances for ``root``, deletes the row from ``SessionStore``,
    removes linked in-memory threads across ``REGISTRY`` (attaching a fresh or
    surviving thread when active), and unlinks every linked GUI thread JSON on
    disk so a deleted mirrored conversation can never resurrect after restart.
    """
    sid = str(sid or "").strip()
    if not sid:
        return False, []
    from .. import session_store

    rk = _norm_root_key(root)
    _mark_store_session_deleted(root, sid)

    with REGISTRY._lock:
        matching_states = sorted(
            (st for st in REGISTRY._states.values() if _norm_root_key(st.root) == rk),
            key=lambda s: str(s.session_id),
        )

    removed_tids: list[str] = []
    with contextlib.ExitStack() as stack:
        for st in matching_states:
            stack.enter_context(st._mirror_lock)
        with session_store.SessionStore(root) as store:
            deleted = store.delete_session(sid)
        if not deleted:
            _unmark_store_session_deleted(root, sid)
            return False, []

        tdir = threads_dir(root)
        for st in matching_states:
            st_removed: list[str] = []
            was_active = False
            with st.lock:
                for tid, rec in list(st.threads.items()):
                    linked_sid = str(rec.get("session_store_id") or "")
                    if linked_sid == sid:
                        st_removed.append(tid)
                for tid in st_removed:
                    st.threads.pop(tid, None)
                    removed_tids.append(tid)
                if st_removed and st.thread_id in st_removed:
                    was_active = True
                    st._scrub_cache.clear()
                    if st.threads:
                        st._attach_thread(
                            max(st.threads.values(),
                                key=lambda r: float(r.get("updated_at") or 0))
                        )
                    else:
                        fresh = st._new_thread_locked()
                        st.threads[fresh["id"]] = fresh
                        st._attach_thread(fresh)
            if st_removed:
                with st._thread_io:
                    for tid in st_removed:
                        try:
                            (tdir / (tid + ".json")).unlink()
                        except FileNotFoundError:
                            pass
                        except OSError as exc:
                            sys.stderr.write(
                                "[gui] could not delete linked thread %s: %s\n"
                                % (tid, exc)
                            )
                if was_active:
                    st._recover_review()
                    st.bus.publish("msgs_clear")
                st.bus.publish("status")

        # Also reconcile any linked thread JSONs on disk not loaded in REGISTRY
        # (e.g., beyond MAX_THREADS or from an earlier/standalone State).
        for _, p in _scan_thread_entries(root):
            try:
                raw = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(raw, dict) and str(raw.get("session_store_id") or "") == sid:
                tid_disk = str(raw.get("id") or p.stem)
                if tid_disk not in removed_tids:
                    removed_tids.append(tid_disk)
                try:
                    p.unlink()
                except FileNotFoundError:
                    pass
                except OSError as exc:
                    sys.stderr.write(
                        "[gui] could not delete linked thread %s: %s\n" % (p, exc)
                    )

    return True, removed_tids


def install_runner() -> None:
    """Route reviews opened by the loop/scaffold code into the page, blocking
    the job thread until the user decides."""
    def runner(*, page, nonce, writer, timeout, on_discard, diffs, task,
               clause_texts=None):
        diffs = diffs if diffs is not None else []
        rv = STATE.stage_review({
            "task": task, "diffs": diffs, "writer": writer,
            "on_discard": on_discard, "partial_ok": on_discard is None,
            "loop_checkpoint": on_discard is None,
            "clause_texts": clause_texts})
        job = STATE.job
        deadline = time.time() + float(timeout or 1800)
        while not rv.done.wait(0.5):
            if STATE.bus.closed and rv.root is not None and on_discard is None:
                # Closing the GUI is not a decision. Detach the waiter so a
                # later timeout/cancellation cannot retire the saved review.
                with STATE.apply_lock:
                    if not rv.outcome:
                        rv.loop_checkpoint = False
                        return "pending", "Review pending; nothing was written."
                break
            if time.time() > deadline:
                with STATE.apply_lock:
                    with STATE.lock:
                        already = bool(rv.outcome)
                    if not already:
                        STATE._finish_review(
                            rv, "timeout",
                            "Review window timed out; nothing was written.",
                            discard=on_discard is not None)
                break
            if job is not None and job.cancelled:
                with STATE.apply_lock:
                    with STATE.lock:
                        already = bool(rv.outcome)
                    if not already:
                        STATE._finish_review(
                            rv, "cancelled",
                            "Cancelled; nothing was written.",
                            discard=on_discard is not None)
                break
        with STATE.lock:
            return rv.outcome, rv.detail

    review_mod.RUNNER = runner


def uninstall_runner() -> None:
    review_mod.RUNNER = None


def _gui_permission_hook(info: dict) -> tuple[bool, str]:
    return STATE.request_permission(info)


_gui_permission_hook.active_external_write_roots = (
    lambda: STATE.active_external_write_roots()
)
_gui_permission_hook.active_local_service_ports = (
    lambda: STATE.active_local_service_ports()
)
_gui_permission_hook.revalidate_policy_grants = (
    lambda cfg=None, root=None: STATE.revalidate_policy_grants(
        cfg=cfg, root=root)
)
_gui_permission_hook.has_workspace_write_grant = (
    lambda root=None: STATE.has_workspace_write_grant(root=root))
_gui_permission_hook.has_sandbox_workspace_shell_grant = (
    lambda root=None: STATE.has_sandbox_workspace_shell_grant(root=root))


def install_permission_broker() -> None:
    """Route gated tool calls (web fetch, package install, unapproved shell
    command, sensitive file read) into the page: the worker thread parks in
    `STATE.request_permission` until the modal answers. Installed alongside
    the review runner while the GUI server serves; the CLI never installs a
    hook, so headless runs keep their historical "disabled in config"
    errors instead of waiting on a human who is not there."""
    security.install_permission_hook(_gui_permission_hook)
    security.set_active_grant_providers(
        external_write_roots=lambda: STATE.active_external_write_roots(),
        local_service_ports=lambda: STATE.active_local_service_ports(),
    )


def uninstall_permission_broker() -> None:
    """Deactivate the broker and release any thread still waiting (a denied
    run pivots on `DENIED_MESSAGE`; the job ends anyway during shutdown)."""
    security.install_permission_hook(None)
    STATE.deny_all_permissions("server shutting down")


def _tee_write(text: str) -> None:
    """Route captured stdout/stderr to the active session's terminal buffer."""
    STATE.term_write(text)


def install_tee() -> tuple:
    """Mirror stdout/stderr into the active session's terminal pane; returns
    the originals."""
    orig = (sys.stdout, sys.stderr)
    sys.stdout = Tee(orig[0], _tee_write)
    sys.stderr = Tee(orig[1], _tee_write)
    return orig


def uninstall_tee(orig: tuple) -> None:
    sys.stdout, sys.stderr = orig
