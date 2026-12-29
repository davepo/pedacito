"""Unified persistent session store: conversation turns + branching trees.

    from . import session_store
    store = session_store.SessionStore(root)
    sess = store.create_session(title="Fix login")
    store.append_turn(sess.session_id, "user", "please fix the login bug")
    print(store.render_tree(sess.session_id))

One local SQLite database (WAL mode, ``synchronous = NORMAL``,
``foreign_keys = ON``, ``busy_timeout = 5000``) holds every session, its
branches and its turns.  It lives at ``<project>/.pedacito/sessions.db``, or
``USER_STATE_DIR / "sessions" / "global" / "sessions.db"`` when ``root is
None`` (the GUI's project-less mode and anything else that runs with no
project).  Every stored turn is redacted (``safety.redact`` +
``security.redact_secrets_in_text``) before it is written.

This unifies the three previously disconnected stores -- the markdown session
logs (``sessions.py``), the linear conversation JSON (``checkpoint.py``) and
the time-travel DAG (``checkpoints.py``) -- into one durable, queryable record.
``rewind`` stays in lockstep with ``checkpoints.restore_checkpoint`` through
the ``checkpoint_id`` foreign reference on each turn.
"""

from __future__ import annotations

import copy
import json
import logging
import os
import re
import shutil
import sqlite3
import time
import unicodedata
import uuid
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any

from . import config as config_mod
from .index import state_dir
from .sqlite_store import SQLiteStore

logger = logging.getLogger(__name__)
_SESSION_STORE_ERRORS = (
    OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError,
    ImportError, sqlite3.Error,
)

DB_NAME = "sessions.db"
GLOBAL_SESSIONS_SUBDIR = Path("sessions") / "global"
SCHEMA_VERSION = 5
# WP-8102: `PRAGMA user_version` marker, stamped on open so a reopened DB can
# be told apart from a pre-FTS5 one independently of the table layout
# (`schema_meta.schema_version`).
USER_VERSION = 2

# WP02: durable staged-review records (`review.ReviewQueue` persistence). One
# row per (session, review, revision); the record payload is data only -- a
# writer/on_discard callback is never stored, so a recovered review re-arms
# its writer from the host, never from the database.
STAGED_REVIEW_SCHEMA_VERSION = 1
# Lifecycle states a staged-review record may carry. `pending` is the only
# pre-decision state; the rest are terminal (history is never mutated).
STAGED_REVIEW_STATUSES = ("pending", "applied", "cancelled", "expired",
                          "stale", "superseded")
_STAGED_REVIEW_DECIDED = ("applied", "cancelled", "expired", "stale")

# `distill_summary()` never returns more than this many characters, whatever
# a caller asks for (the moat: a pinned summary must stay small).
SUMMARY_HARD_MAX_CHARS = 4000
SUMMARY_DEFAULT_CHARS = 2400

_DEFAULT_BRANCH = "main"

# The `mode` values a session may carry (`sessions.mode`).
SESSION_MODES = ("ask", "chat", "tui", "gui", "acp", "daemon", "auto",
                 "goal", "scratchpad", "task")

_TURN_ROLES = ("user", "assistant", "system", "tool", "summary")


def _now() -> float:
    return time.time()


def _new_id(prefix: str) -> str:
    """A collision-free id: ``<prefix>_<uuid hex>``."""
    return f"{prefix}_{uuid.uuid4().hex}"


def new_session_id() -> str:
    return _new_id("ses")


def new_turn_id() -> str:
    return _new_id("trn")


# -- session naming & subagent label helpers (WP-9112) ---------------------

_BOILERPLATE_PREFIXES = (
    "you are auditing ",
    "you are reviewing ",
    "you are analyzing ",
    "you are analysing ",
    "you are inspecting ",
    "you are ",
    "could you please ",
    "can you please ",
    "would you please ",
    "please ",
    "can you ",
    "could you ",
    "would you ",
    "help me ",
    "i need you to ",
    "i want you to ",
)

_CURRENT_TASK_RE = re.compile(
    r"(?im)^\s*(?:\*\*?)?CURRENT\s+TASK(?:\*\*?)?\s*[:\-]?\s*(.*)$"
)
_ORIG_GOAL_RE = re.compile(r"(?i)^\s*ORIGINAL\s+USER\s+GOAL\b[^\n]*(?:\n+|$)")
_MODEL_EXT_RE = re.compile(r"(?i)\.(?:gguf|bin|safetensors|onnx|pt|pth)$")
_MODEL_GGUF_RE = re.compile(r"(?i)[-_.]gguf(?:[-_.].*)?$")
_MODEL_QUANT_RE = re.compile(
    r"(?i)[-_](?:(?:ud|imat|imatrix|dynamic)[-_])*"
    r"(?:i?q[0-9](?:[0-9a-z_]*)|fp(?:16|8|4)|bf16|f16|f32|int[48]|awq|gptq|exl2|mlx|[48]bit|nf4)$"
)
_MODEL_DATE_RE = re.compile(r"[-_](?:20\d{6}|0\d{3})$")
_MODEL_ROLE_TAIL_RE = re.compile(
    r"(?i)[-_](?:instruct|coder|chat|base|hf|it|preview|release|latest|v\d+(?:\.\d+)?)$"
)
_MODEL_PROVIDER_PREFIX_RE = re.compile(
    r"(?i)^(?:ollama|openai|anthropic|lmstudio|local|vllm|llamacpp|lemonade|openrouter|groq|deepseek):"
)
_SLUG_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")


_REDACTED_MARKER_RE = re.compile(r"\[\s*REDACTED\s*\]", re.I)


def _strip_redaction_markers(text: str) -> str:
    """Remove ``[REDACTED]`` corruption from titles and collapse spaces."""
    s = _REDACTED_MARKER_RE.sub(" ", str(text or ""))
    return " ".join(s.split())


def _is_path_token(token: str) -> bool:
    return "/" in token or "\\" in token


def clean_session_title(text: str, max_len: int = 48) -> str:
    """Collapse whitespace, strip common prompt boilerplate / goal wrappers,
    remove ``[REDACTED]`` corruption, and cleanly truncate at a word boundary
    with ``…`` to ``<= max_len`` chars.

    Truncation never cuts inside a path-like token (a token containing ``/`` or
    ``\\``); a whole title that is one long path falls back to its basename.
    Passing ``max_len <= 0`` returns the cleaned single-line title without
    truncation.
    """
    raw = str(text or "")
    if not raw.strip():
        return ""
    # Unwrap auto/goal harness wrappers ("ORIGINAL USER GOAL ... CURRENT TASK").
    upper_head = raw.lstrip()[:40].upper()
    if upper_head.startswith("ORIGINAL USER GOAL") or "CURRENT TASK" in raw.upper():
        m = _CURRENT_TASK_RE.search(raw)
        if m is not None:
            inline = m.group(1).strip()
            if inline:
                raw = inline
            else:
                tail_lines = [
                    ln.strip() for ln in raw[m.end():].splitlines()
                    if ln.strip() and not ln.strip().startswith("**")
                ]
                if tail_lines:
                    raw = tail_lines[0]
        elif upper_head.startswith("ORIGINAL USER GOAL"):
            stripped = _ORIG_GOAL_RE.sub("", raw, count=1)
            for ln in stripped.splitlines():
                ln_s = ln.strip().lstrip("#").strip()
                if ln_s and not ln_s.startswith("**"):
                    raw = ln_s
                    break
    s = " ".join(raw.split())
    if not s:
        return ""
    s = _strip_redaction_markers(s)
    if not s:
        return ""
    # Iteratively strip leading boilerplate phrases while keeping non-empty text.
    changed = True
    while changed:
        changed = False
        low = s.lower()
        for prefix in _BOILERPLATE_PREFIXES:
            if low.startswith(prefix):
                rest = s[len(prefix):].lstrip(" :,-")
                if rest:
                    s = rest
                    changed = True
                    break
    if max_len <= 0 or len(s) <= max_len:
        return s
    if max_len == 1:
        return "…"
    budget = max_len - 1
    if s[budget].isspace():
        head = s[:budget]
    else:
        token_start = s.rfind(" ", 0, budget) + 1
        token_end = s.find(" ", budget)
        if token_end == -1:
            token_end = len(s)
        token = s[token_start:token_end]
        if _is_path_token(token):
            if token_start == 0:
                # Whole title (or its leading token) is one long path: use the
                # basename instead of chopping in the middle of the path.
                base = token.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
                base = base or token
                if token_end == len(s) and len(base) <= max_len:
                    return base
                head = base if len(base) <= budget else base[:budget]
            else:
                head = s[:token_start].rstrip(" ,;:-|·")
        else:
            cut = s.rfind(" ", 0, budget)
            if cut >= max(1, budget // 2):
                head = s[:cut]
            else:
                head = s[:budget]
    head = head.rstrip(" ,;:-|·")
    if not head:
        head = s[:budget].rstrip()
    return head[:budget] + "…"


def derive_session_title(text: str, fallback: str = "",
                         max_len: int = 48) -> str:
    """Return a meaningful, clean single-line session title.

    Strips boilerplate/newlines/``[REDACTED]`` via :func:`clean_session_title`,
    uses ``fallback`` when the text yields nothing, and finally falls back to
    ``"Session"`` so a derived title is never empty.
    """
    cleaned = clean_session_title(text, max_len=0)
    if not cleaned:
        cleaned = clean_session_title(fallback, max_len=0) if fallback else ""
    if not cleaned:
        cleaned = "Session"
    if max_len and max_len > 0 and len(cleaned) > max_len:
        return clean_session_title(cleaned, max_len=max_len)
    return cleaned


def short_model_tag(model_id: str, profile_name: str = "") -> str:
    """Produce a compact readable model tag (<= 16 chars) for subagent labels.

    Strips directory/provider prefixes, ``-GGUF.*`` and quantization suffixes
    (``-Q6_K``, ``-Q4_K_M``, ``-UD-IQ4_XS``, ``-IQ3_S``, etc.), falling back to
    ``profile_name`` when ``model_id`` is empty.
    """
    raw = str(model_id or "").strip() or str(profile_name or "").strip()
    if not raw:
        return ""
    name = raw.rsplit("/", 1)[-1].rsplit("\\", 1)[-1].strip()
    name = _MODEL_PROVIDER_PREFIX_RE.sub("", name).strip()
    name = name.replace(":", "-")
    name = _MODEL_EXT_RE.sub("", name)
    name = _MODEL_GGUF_RE.sub("", name)
    for _ in range(4):
        nxt = _MODEL_QUANT_RE.sub("", name)
        if nxt == name:
            break
        name = nxt
    name = _MODEL_DATE_RE.sub("", name)
    # Trim trailing packaging qualifiers (-Coder/-Instruct/-Chat/...) when the
    # tag still exceeds 16 chars so size-bearing names like Qwopus3.5-9B fit.
    for _ in range(3):
        if len(name) <= 16:
            break
        nxt = _MODEL_ROLE_TAIL_RE.sub("", name)
        if nxt == name or not nxt:
            break
        name = nxt
    name = name.strip("-_. ")
    if not name:
        name = raw.rsplit("/", 1)[-1].rsplit("\\", 1)[-1].strip()
    if len(name) <= 16:
        return name
    head = name[:16]
    for sep in ("-", "_"):
        idx = head.rfind(sep)
        if idx >= 8:
            head = head[:idx]
            break
    return head.rstrip("-_. ") or name[:16]


def next_subagent_seq(store: SessionStore, parent_session_id: str) -> int:
    """Return the 1-based sequence number for the next subagent under
    ``parent_session_id`` by counting existing subagent rows in ``store``."""
    pid = str(parent_session_id or "").strip()
    if not pid or store is None or getattr(store, "_missing", True):
        return 1
    conn = getattr(store, "_conn", None)
    if conn is None:
        return 1
    count = 0
    with store._lock:
        rows = conn.execute(
            "SELECT metadata_json FROM sessions"
            " WHERE metadata_json LIKE '%\"subagent\"%'"
        ).fetchall()
    for row in rows:
        meta = SessionStore._loads(row["metadata_json"])
        if not meta.get("subagent"):
            continue
        p_store = str(meta.get("parent_store_id") or "").strip()
        p_sid = str(meta.get("parent_session_id") or "").strip()
        if pid in (p_store, p_sid):
            count += 1
    return count + 1


def format_subagent_title(
    *,
    seq: int,
    role: str,
    model_id: str = "",
    profile_name: str = "",
    brief: str = "",
    evidence_scope: tuple[str, ...] | list[str] = (),
    ts: float | None = None,
) -> str:
    """Format a compact subagent session title, e.g.
    ``[sub-01 · explore · Qwopus3.5-9B] pedacito/diagnostics.py · 1213-1345``."""
    seq_num = max(1, int(seq or 1))
    role_tag = str(role or "subagent").strip().lower() or "subagent"
    model_tag = short_model_tag(model_id, profile_name)
    parts = [f"sub-{seq_num:02d}", role_tag]
    if model_tag:
        parts.append(model_tag)
    header = "[" + " · ".join(parts) + "]"
    topic = ""
    for item in (evidence_scope or ()):
        cand = str(item or "").strip()
        if cand:
            topic = clean_session_title(cand, max_len=40) if len(cand) > 40 else cand
            break
    if not topic:
        topic = clean_session_title(brief, max_len=36)
    dt = datetime.fromtimestamp(float(ts)) if ts is not None else datetime.now()
    stamp = dt.strftime("%m%d-%H%M")
    if topic:
        return f"{header} {topic} · {stamp}"
    return f"{header} {stamp}"


def session_slug(text: str, max_len: int = 32) -> str:
    """Return a safe lowercase ASCII ``[a-z0-9-]`` filename slug, or ``''``."""
    if max_len <= 0:
        return ""
    cleaned = clean_session_title(str(text or ""), max_len=max(max_len * 2, 64))
    if not cleaned:
        return ""
    ascii_text = (
        unicodedata.normalize("NFKD", cleaned)
        .encode("ascii", "ignore")
        .decode("ascii")
        .lower()
    )
    slug = _SLUG_NON_ALNUM_RE.sub("-", ascii_text).strip("-")
    if not slug:
        return ""
    if len(slug) <= max_len:
        return slug
    head = slug[:max_len]
    cut = head.rfind("-")
    if cut >= max(1, max_len // 2):
        head = head[:cut]
    return head.rstrip("-")


@dataclass(frozen=True)
class SessionRecord:
    session_id: str
    project_root: str
    title: str
    mode: str
    active_branch: str
    head_turn_id: str | None
    created_at: float
    updated_at: float
    metadata: dict[str, Any] = field(default_factory=dict)
    # --- v0.5.4 additive fields (defaults preserve full backwards compat) ---
    pinned: bool = False
    archived: bool = False
    git_branch: str = ""
    pr_url: str = ""
    # --- v0.9.7 / schema v5 organization fields ---
    folder_name: str = ""
    tags: tuple[str, ...] = ()
    parent_session_id: str = ""
    worktree_path: str = ""
    worktree_status: str = ""
    status_badge: str = ""

    @property
    def folder(self) -> str:
        return self.folder_name


@dataclass(frozen=True)
class SearchHit:
    session_id: str
    title: str
    project_root: str
    mode: str
    git_branch: str
    pr_url: str
    pinned: bool
    archived: bool
    updated_at: float
    turn_id: str          # "" when the match came from session title/metadata
    role: str             # "user" | "assistant" | "tool" | "summary" | "title"
    snippet: str          # bounded, redacted inline preview (<= 200 chars)
    rank: float           # BM25 rank (lower is better); 0.0 on LIKE fallback
    metadata: dict[str, Any] = field(default_factory=dict)
    # --- v0.9.7 / schema v5 additive fields ---
    folder_name: str = ""
    tags: tuple[str, ...] = ()
    model: str = ""
    parent_session_id: str = ""
    worktree_path: str = ""
    worktree_status: str = ""
    status_badge: str = ""


@dataclass(frozen=True)
class BranchRecord:
    session_id: str
    branch_name: str
    head_turn_id: str | None
    parent_branch: str | None
    fork_turn_id: str | None
    summary: str
    worktree_path: str
    worktree_branch: str
    created_at: float
    # WP-9316 (Slice 16B): checkpoint-linked branches / attempts.
    checkpoint_id: str = ""
    model: str = ""
    strategy: str = ""
    attempt_id: int = 1
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class TurnNode:
    turn_id: str
    session_id: str
    branch_name: str
    parent_turn_id: str | None
    seq: int
    role: str
    content: str
    model: str = ""
    profile: str = ""
    checkpoint_id: str = ""
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0
    stop_reason: str = ""
    created_at: float = 0.0
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RewindResult:
    ok: bool
    session_id: str
    branch_name: str
    target_turn_id: str
    checkpoint_id: str
    files_restored: int
    files_unchanged: int
    safety_checkpoint_id: str = ""
    detail: str = ""
    restored_files: tuple[str, ...] = ()


@dataclass(frozen=True)
class GcReport:
    """What one `SessionStore.gc()` pass archived, pruned and removed."""

    dry_run: bool
    sessions_archived: int
    tool_turns_pruned: int
    tool_bytes_freed: int
    scratch_files_removed: int
    scratch_bytes_freed: int
    archived_session_ids: tuple[str, ...] = ()
    preserved_summaries: int = 0
    orphan_archives_purged: int = 0


@dataclass(frozen=True)
class CompactionArchive:
    """One EoCC/SAC pre-compaction segment archived for lossless `/rewind`."""

    archive_id: str
    session_id: str
    branch_name: str
    regime: str
    pre_turn_id: str
    tokens_before: int
    tokens_after: int
    prefix_hash: str
    archived_messages_json: str
    handoff_brief: str
    created_at: float
    root_task: dict[str, Any] = field(default_factory=dict)


# --------------------------------------------------------------------------- #
# Durable root-task continuity record (WP-9314 / Slice 14A)
# --------------------------------------------------------------------------- #

ROOT_TASK_SCHEMA_VERSION = 1

_ROOT_TASK_LIST_FIELDS = (
    "objectives", "decisions", "constraints", "remaining_work",
    "failing_checks", "pending_approvals", "receipts",
)
_ROOT_TASK_ITEM_KEYS = (
    "id", "event_id", "receipt_id", "approval_id", "decision_id",
    "check_id", "requirement_id", "key", "name", "sha", "receipt",
)
_ROOT_TASK_FAILURE_STATUSES = frozenset({
    "fail", "failed", "failing", "error", "blocked", "cancelled",
    "canceled", "timeout", "timed_out", "unverified", "pending", "skipped",
})


def _rt_norm_path(value: Any) -> str:
    text = str(value or "").strip().replace("\\", "/")
    if not text:
        return ""
    try:
        return str(Path(text).expanduser().resolve())
    except (OSError, RuntimeError, ValueError):
        return text.rstrip("/")


def _rt_norm_revision(value: Any) -> Any:
    if value is None or value == "":
        return None
    if hasattr(value, "to_dict") and callable(value.to_dict):
        try:
            value = value.to_dict()
        except Exception:
            value = str(value)
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, val in value.items():
            if key in ("index_generation", "mutation_seq"):
                try:
                    out[key] = int(val or 0)
                except (TypeError, ValueError):
                    out[key] = 0
            elif key == "git_head":
                out[key] = str(val or "")
            else:
                out[key] = copy.deepcopy(val)
        return out
    text = str(value).strip()
    return text or None


def _rt_as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        return [copy.deepcopy(v) for v in value]
    return [copy.deepcopy(value)]


def _rt_item_key(item: Any) -> str:
    if isinstance(item, dict):
        for key in _ROOT_TASK_ITEM_KEYS:
            val = item.get(key)
            if val is not None and str(val).strip():
                return f"{key}:{val}"
        try:
            return "json:" + json.dumps(
                item, sort_keys=True, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            return "repr:" + repr(item)
    if isinstance(item, str):
        return "str:" + item
    try:
        return "json:" + json.dumps(
            item, sort_keys=True, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return "repr:" + repr(item)


def _rt_merge_list(existing: list[Any], incoming: list[Any]) -> list[Any]:
    """Append items without duplicating a replayed id/text; latest wins."""
    out = [copy.deepcopy(v) for v in existing]
    index: dict[str, int] = {}
    for i, item in enumerate(out):
        index.setdefault(_rt_item_key(item), i)
    for item in incoming:
        key = _rt_item_key(item)
        if key in index:
            i = index[key]
            if out[i] != item:
                out[i] = copy.deepcopy(item)
            continue
        index[key] = len(out)
        out.append(copy.deepcopy(item))
    return out


def _rt_merge_spend(current: Any, incoming: Any) -> Any:
    """Merge cumulative spend snapshots without double-counting a replay."""
    if incoming is None:
        return copy.deepcopy(current)
    if isinstance(current, dict) and isinstance(incoming, dict):
        out = copy.deepcopy(current)
        for key, val in incoming.items():
            old = out.get(key)
            if (isinstance(old, (int, float)) and not isinstance(old, bool)
                    and isinstance(val, (int, float))
                    and not isinstance(val, bool)):
                if str(key).startswith("max_") or str(key) in (
                        "budget", "limit", "max_cost", "max_minutes"):
                    out[key] = val
                else:
                    out[key] = max(old, val)
            else:
                out[key] = copy.deepcopy(val)
        return out
    if (isinstance(current, (int, float)) and not isinstance(current, bool)
            and isinstance(incoming, (int, float))
            and not isinstance(incoming, bool)):
        return max(current, incoming)
    if current in (None, {}, 0, 0.0) and incoming is not None:
        return copy.deepcopy(incoming)
    return copy.deepcopy(current)


def _rt_spend_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return copy.deepcopy(value)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return {"cost_usd": float(value)}
    return {}


class _CallableVersionList(list):
    def __call__(self):
        return [copy.deepcopy(v) for v in self]


def _version_digest(value: Any) -> str:
    import hashlib
    blob = json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:32]


def _criteria_entry_text(item: Any) -> str:
    if isinstance(item, dict):
        return str(item.get("text") or item.get("criterion")
                   or item.get("description") or item.get("name")
                   or item.get("requirement") or "").strip()
    return str(item or "").strip()


def _criteria_entry_key(item: Any, idx: int = 0) -> str:
    if isinstance(item, dict):
        for key in ("id", "req_id", "requirement_id", "key", "name"):
            if item.get(key) not in (None, ""):
                return f"{key}:{item.get(key)}"
    text = _criteria_entry_text(item)
    return "text:" + text if text else f"idx:{idx}"


def _norm_criteria_items(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, (str, dict)):
        value = [value]
    out: list[Any] = []
    for idx, item in enumerate(value, 1):
        if isinstance(item, dict):
            row = copy.deepcopy(item)
            text = _criteria_entry_text(row)
            row.setdefault("text", text)
            row.setdefault("id", row.get("req_id")
                           or row.get("requirement_id") or f"C{idx}")
            out.append(row)
        else:
            text = str(item or "").strip()
            if text:
                out.append(text)
    return out


def diff_criteria_state(old: Any, new: Any) -> dict[str, Any]:
    import copy as _copy
    import difflib
    old_n = _norm_criteria_items(old)
    new_n = _norm_criteria_items(new)
    old_map = {_criteria_entry_key(v, i): v for i, v in enumerate(old_n, 1)}
    new_map = {_criteria_entry_key(v, i): v for i, v in enumerate(new_n, 1)}
    added = [new_map[k] for k in new_map if k not in old_map]
    removed = [old_map[k] for k in old_map if k not in new_map]
    changed: list[dict[str, Any]] = []
    unchanged: list[Any] = []
    for key, val in new_map.items():
        if key not in old_map:
            continue
        if old_map[key] != val:
            changed.append({"id": key, "old": _copy.deepcopy(old_map[key]),
                            "new": _copy.deepcopy(val),
                            "old_text": _criteria_entry_text(old_map[key]),
                            "new_text": _criteria_entry_text(val)})
        else:
            unchanged.append(_copy.deepcopy(val))
    diff = "".join(difflib.unified_diff(
        [f"- {_criteria_entry_text(old_map[k])}\n" for k in old_map],
        [f"+ {_criteria_entry_text(new_map[k])}\n" for k in new_map],
        fromfile="criteria-old", tofile="criteria-new"))
    return {"added": added, "removed": removed, "changed": changed,
            "unchanged": unchanged, "diff": diff, "unified_diff": diff,
            "changed_any": bool(added or removed or changed),
            "old_digest": _version_digest(old_n),
            "new_digest": _version_digest(new_n)}


@dataclass
class RootTaskRecord:
    """Canonical, backward-compatible root-task state for continuity across
    compaction and process restart.

    Preserves decisions, objectives, constraints, remaining work, failing
    checks, ownership, pending approvals, receipts and spend, together with the
    current attempt/workspace/worktree identity used to reject stale evidence.
    """

    root_task_id: str = ""
    objective: str = ""
    objectives: list[Any] = field(default_factory=list)
    decisions: list[Any] = field(default_factory=list)
    constraints: list[Any] = field(default_factory=list)
    remaining_work: list[Any] = field(default_factory=list)
    failing_checks: list[Any] = field(default_factory=list)
    ownership: dict[str, Any] = field(default_factory=dict)
    pending_approvals: list[Any] = field(default_factory=list)
    receipts: list[Any] = field(default_factory=list)
    spend: Any = field(default_factory=dict)
    attempt_id: int = 1
    workspace_revision: Any = None
    worktree_path: str = ""
    worktree_branch: str = ""
    met_objectives: list[str] = field(default_factory=list)
    objective_evidence: dict[str, Any] = field(default_factory=dict)
    applied_events: list[str] = field(default_factory=list)
    status: str = "active"
    created_at: float = 0.0
    updated_at: float = 0.0
    schema_version: int = ROOT_TASK_SCHEMA_VERSION
    # WP-9316 (Slice 16B): versioned criteria/plan state lives behind the same
    # root-task contract; every version is append-only and diffable.
    criteria: list[Any] = field(default_factory=list)
    criteria_versions: list[Any] = field(default_factory=list)
    plan_versions: list[Any] = field(default_factory=list)
    criteria_version: int = 0
    plan_version: int = 0

    def __post_init__(self) -> None:
        self.root_task_id = str(self.root_task_id or "")
        self.objective = str(self.objective or "")
        for name in _ROOT_TASK_LIST_FIELDS:
            value = getattr(self, name)
            setattr(self, name, _rt_as_list(value))
        self.criteria = _rt_as_list(self.criteria)
        self.criteria_versions = _CallableVersionList(
            _rt_as_list(self.criteria_versions))
        self.plan_versions = _CallableVersionList(
            _rt_as_list(self.plan_versions))
        for _ver_field in ("criteria_version", "plan_version"):
            try:
                setattr(self, _ver_field, max(0, int(
                    getattr(self, _ver_field) or 0)))
            except (TypeError, ValueError):
                setattr(self, _ver_field, 0)
        if not isinstance(self.ownership, dict):
            self.ownership = (
                {"owner": self.ownership} if self.ownership else {})
        else:
            self.ownership = copy.deepcopy(self.ownership)
        try:
            self.attempt_id = max(1, int(self.attempt_id or 1))
        except (TypeError, ValueError):
            self.attempt_id = 1
        self.workspace_revision = _rt_norm_revision(self.workspace_revision)
        self.worktree_path = str(self.worktree_path or "")
        self.worktree_branch = str(self.worktree_branch or "")
        self.met_objectives = [str(v) for v in self.met_objectives if str(v)]
        if not isinstance(self.objective_evidence, dict):
            self.objective_evidence = {}
        else:
            self.objective_evidence = copy.deepcopy(self.objective_evidence)
        if not isinstance(self.applied_events, list):
            self.applied_events = []
        self.status = str(self.status or "active")
        try:
            self.created_at = float(self.created_at or 0.0)
            self.updated_at = float(self.updated_at or 0.0)
            self.schema_version = int(
                self.schema_version or ROOT_TASK_SCHEMA_VERSION)
        except (TypeError, ValueError):
            self.created_at = 0.0
            self.updated_at = 0.0
            self.schema_version = ROOT_TASK_SCHEMA_VERSION

    # -- mapping conveniences ------------------------------------------------
    def __getitem__(self, key: str) -> Any:
        data = self.to_dict()
        if key in data:
            return data[key]
        alias = {"objective_text": "objective", "goal": "objective",
                 "worktree": "worktree_path"}.get(key)
        if alias:
            return data[alias]
        raise KeyError(key)

    def get(self, key: str, default: Any = None) -> Any:
        try:
            return self[key]
        except KeyError:
            return default

    def keys(self):
        return self.to_dict().keys()

    def items(self):
        return self.to_dict().items()

    def __iter__(self):
        return iter(self.to_dict())

    def __eq__(self, other: Any) -> bool:
        if isinstance(other, RootTaskRecord):
            return self.to_dict() == other.to_dict()
        if isinstance(other, dict):
            return self.to_dict() == other
        return NotImplemented

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": int(self.schema_version),
            "root_task_id": self.root_task_id,
            "objective": self.objective,
            "objectives": copy.deepcopy(self.objectives),
            "decisions": copy.deepcopy(self.decisions),
            "constraints": copy.deepcopy(self.constraints),
            "remaining_work": copy.deepcopy(self.remaining_work),
            "failing_checks": copy.deepcopy(self.failing_checks),
            "ownership": copy.deepcopy(self.ownership),
            "pending_approvals": copy.deepcopy(self.pending_approvals),
            "receipts": copy.deepcopy(self.receipts),
            "spend": copy.deepcopy(self.spend),
            "attempt_id": int(self.attempt_id),
            "workspace_revision": copy.deepcopy(self.workspace_revision),
            "worktree_path": self.worktree_path,
            "worktree_branch": self.worktree_branch,
            "met_objectives": list(self.met_objectives),
            "objective_evidence": copy.deepcopy(self.objective_evidence),
            "applied_events": list(self.applied_events),
            "status": self.status,
            "created_at": float(self.created_at),
            "updated_at": float(self.updated_at),
            "criteria": copy.deepcopy(self.criteria),
            "criteria_versions": copy.deepcopy(self.criteria_versions),
            "plan_versions": copy.deepcopy(self.plan_versions),
            "criteria_version": int(self.criteria_version),
            "plan_version": int(self.plan_version),
        }

    @classmethod
    def from_dict(cls, data: Any = None) -> "RootTaskRecord":
        if isinstance(data, RootTaskRecord):
            return copy.deepcopy(data)
        if hasattr(data, "to_dict") and callable(data.to_dict):
            try:
                data = data.to_dict()
            except Exception:
                data = None
        if not isinstance(data, dict):
            data = {}
        raw = data
        # Nested legacy shapes: {"root_task": {...}} or {"state": {...}}.
        for wrapper in ("root_task", "state"):
            if isinstance(raw.get(wrapper), dict) and len(raw) <= 4:
                raw = raw[wrapper]
                break

        def pick(*keys: str, default: Any = None) -> Any:
            for key in keys:
                if key in raw and raw[key] is not None:
                    return raw[key]
            return default

        objective = pick("objective", "goal", "user_goal", "task", default="")
        objectives = _rt_as_list(pick("objectives", "goals", default=[]))
        if not objectives and "objective_list" in raw:
            objectives = _rt_as_list(raw.get("objective_list"))
        ownership = pick("ownership", "owners", default={})
        if not isinstance(ownership, dict):
            ownership = {"owner": ownership} if ownership else {}
        for src_key in ("owner", "worktree", "worktree_dir"):
            if src_key in raw and src_key not in ownership:
                if src_key == "owner":
                    ownership["owner"] = raw[src_key]
        spend = pick("spend", "cost", "usage", default={})
        if not isinstance(spend, dict) and not isinstance(
                spend, (int, float)):
            spend = {}
        attempt = pick("attempt_id", "attempt", default=1)
        try:
            attempt_id = max(1, int(attempt or 1))
        except (TypeError, ValueError):
            attempt_id = 1
        record = cls(
            root_task_id=str(pick("root_task_id", "task_id", "id",
                                  default="") or ""),
            objective=str(objective or ""),
            objectives=objectives,
            decisions=_rt_as_list(pick("decisions", "decided", default=[])),
            constraints=_rt_as_list(
                pick("constraints", "rules", "invariants", default=[])),
            remaining_work=_rt_as_list(
                pick("remaining_work", "remaining", "work_remaining",
                     "todos", "todo", default=[])),
            failing_checks=_rt_as_list(
                pick("failing_checks", "failed_checks", "failures",
                     default=[])),
            ownership=ownership,
            pending_approvals=_rt_as_list(
                pick("pending_approvals", "approvals", default=[])),
            receipts=_rt_as_list(pick("receipts", "receipt", default=[])),
            spend=spend,
            attempt_id=attempt_id,
            workspace_revision=pick(
                "workspace_revision", "revision", "workspace_rev", default=None),
            worktree_path=str(
                pick("worktree_path", "worktree_dir", "worktree", default="")
                or ""),
            worktree_branch=str(
                pick("worktree_branch", "branch", default="") or ""),
            met_objectives=[
                str(v) for v in _rt_as_list(
                    pick("met_objectives", "completed_objectives", default=[]))
            ],
            objective_evidence=pick(
                "objective_evidence", "evidence", default={})
            if isinstance(pick("objective_evidence", "evidence", default={}),
                          dict) else {},
            applied_events=[
                str(v) for v in _rt_as_list(
                    pick("applied_events", "replayed_event_ids", default=[]))
            ],
            status=str(pick("status", default="active") or "active"),
            created_at=float(pick("created_at", default=0.0) or 0.0),
            updated_at=float(pick("updated_at", default=0.0) or 0.0),
            schema_version=int(
                pick("schema_version", "version",
                     default=ROOT_TASK_SCHEMA_VERSION)
                or ROOT_TASK_SCHEMA_VERSION),
            criteria=_rt_as_list(pick("criteria", default=[])),
            criteria_versions=_rt_as_list(
                pick("criteria_versions", default=[])),
            plan_versions=_rt_as_list(pick("plan_versions", default=[])),
            criteria_version=int(
                pick("criteria_version", default=0) or 0),
            plan_version=int(pick("plan_version", default=0) or 0),
        )
        # Deduplicate replayed entries from older persisted records too.
        for name in _ROOT_TASK_LIST_FIELDS:
            setattr(record, name, _rt_merge_list([], getattr(record, name)))
        return record

    # -- mutation / merge helpers -------------------------------------------
    def touch(self) -> None:
        self.updated_at = time.time()
        if not self.created_at:
            self.created_at = self.updated_at

    def merge(self, other: Any) -> "RootTaskRecord":
        """Merge another snapshot/event set into this record idempotently."""
        incoming = RootTaskRecord.from_dict(other)
        if incoming.root_task_id:
            self.root_task_id = incoming.root_task_id
        if incoming.objective:
            self.objective = incoming.objective
        for name in _ROOT_TASK_LIST_FIELDS:
            setattr(self, name, _rt_merge_list(
                getattr(self, name), getattr(incoming, name)))
        if incoming.ownership:
            self.ownership.update(copy.deepcopy(incoming.ownership))
        if incoming.spend not in ({}, None):
            self.spend = _rt_merge_spend(self.spend, incoming.spend)
        self.attempt_id = max(self.attempt_id, incoming.attempt_id)
        if incoming.workspace_revision is not None:
            self.workspace_revision = copy.deepcopy(
                incoming.workspace_revision)
        if incoming.worktree_path:
            self.worktree_path = incoming.worktree_path
        if incoming.worktree_branch:
            self.worktree_branch = incoming.worktree_branch
        self.met_objectives = list(dict.fromkeys(
            [*self.met_objectives, *incoming.met_objectives]))
        if incoming.objective_evidence:
            self.objective_evidence.update(
                copy.deepcopy(incoming.objective_evidence))
        self.applied_events = list(dict.fromkeys(
            [*self.applied_events, *incoming.applied_events]))
        if incoming.status and incoming.status != "active":
            self.status = incoming.status
        self.created_at = min(
            [v for v in (self.created_at, incoming.created_at) if v] or [0.0])
        self.updated_at = max(self.updated_at, incoming.updated_at)
        for name in ("criteria", "criteria_versions", "plan_versions"):
            current = getattr(self, name)
            merged = _rt_merge_list(current, getattr(incoming, name))
            if name != "criteria":
                merged = _CallableVersionList(merged)
            setattr(self, name, merged)
        self.criteria_version = max(self.criteria_version,
                                    incoming.criteria_version)
        self.plan_version = max(self.plan_version, incoming.plan_version)
        return self

    def record_decision(self, item: Any) -> bool:
        before = len(self.decisions)
        self.decisions = _rt_merge_list(self.decisions, [item])
        changed = len(self.decisions) != before or (
            bool(self.decisions) and self.decisions[-1] != item)
        self.touch()
        return changed

    def record_constraint(self, item: Any) -> bool:
        before = len(self.constraints)
        self.constraints = _rt_merge_list(self.constraints, [item])
        self.touch()
        return len(self.constraints) != before

    def set_remaining_work(self, items: Any) -> None:
        self.remaining_work = _rt_merge_list([], _rt_as_list(items))
        self.touch()

    def record_remaining_work(self, item: Any) -> bool:
        before = len(self.remaining_work)
        self.remaining_work = _rt_merge_list(self.remaining_work, [item])
        self.touch()
        return len(self.remaining_work) != before

    def record_failing_check(self, item: Any) -> bool:
        before = len(self.failing_checks)
        self.failing_checks = _rt_merge_list(self.failing_checks, [item])
        self.touch()
        return len(self.failing_checks) != before

    def clear_failing_check(self, item_or_id: Any) -> bool:
        key = _rt_item_key(item_or_id)
        kept = [v for v in self.failing_checks if _rt_item_key(v) != key]
        changed = len(kept) != len(self.failing_checks)
        self.failing_checks = kept
        if changed:
            self.touch()
        return changed

    def set_ownership(self, **fields: Any) -> None:
        self.ownership.update(copy.deepcopy(fields))
        self.touch()

    # -- WP-9316 (Slice 16B): versioned criteria / plan state --------------
    def _record_criteria_snapshot(self, criteria: Any, *, note: str = "",
                                  actor: str = "",
                                  version: int | None = None
                                  ) -> dict[str, Any]:
        content = _norm_criteria_items(criteria)
        next_v = (int(version) if version is not None
                  else int(self.criteria_version or 0) + 1)
        entry = {
            "version": next_v,
            "parent_version": max(0, next_v - 1),
            "criteria": copy.deepcopy(content),
            "content": copy.deepcopy(content),
            "digest": _version_digest(content),
            "note": str(note or ""),
            "actor": str(actor or ""),
            "created_at": time.time(),
        }
        for i, existing in enumerate(self.criteria_versions):
            if isinstance(existing, dict) \
                    and int(existing.get("version") or 0) == next_v:
                self.criteria_versions[i] = entry
                break
        else:
            self.criteria_versions.append(entry)
        self.criteria_version = max(int(self.criteria_version or 0), next_v)
        self.criteria = copy.deepcopy(content)
        self.touch()
        return copy.deepcopy(entry)

    def record_criteria(self, criteria: Any, *, note: str = "",
                        actor: str = "", version: int | None = None
                        ) -> dict[str, Any]:
        return self._record_criteria_snapshot(
            criteria, note=note, actor=actor, version=version)

    update_criteria = record_criteria
    set_criteria = record_criteria

    def list_criteria_versions(self) -> list[dict[str, Any]]:
        return [copy.deepcopy(v) for v in self.criteria_versions]

    criteria_history = list_criteria_versions

    def get_criteria_version_entry(self, version: Any = None
                                   ) -> dict[str, Any] | None:
        if version is None:
            version = self.criteria_version
        try:
            want = int(version)
        except (TypeError, ValueError):
            want = None
        for entry in self.criteria_versions:
            if isinstance(entry, dict) and want is not None \
                    and int(entry.get("version") or 0) == want:
                return copy.deepcopy(entry)
        return None

    def get_criteria_version(self, version: Any = None) -> list[Any]:
        entry = self.get_criteria_version_entry(version)
        if entry is None:
            return []
        content = entry.get("criteria", entry.get("content"))
        return copy.deepcopy(content if isinstance(content, list) else [])

    criteria_at_version = get_criteria_version

    def diff_criteria_versions(self, from_version: Any = None,
                               to_version: Any = None,
                               **kwargs: Any) -> dict[str, Any]:
        if "v1" in kwargs:
            from_version = kwargs["v1"]
        if "v2" in kwargs:
            to_version = kwargs["v2"]
        if from_version is None and to_version is None:
            if len(self.criteria_versions) >= 2:
                from_version = self.criteria_versions[-2].get("version")
                to_version = self.criteria_versions[-1].get("version")
            else:
                from_version = to_version = self.criteria_version
        if to_version is None:
            to_version = self.criteria_version
        def _resolve(v):
            if isinstance(v, list):
                return v
            if isinstance(v, dict):
                return v.get("criteria", v.get("content", []))
            return self.get_criteria_version(v)
        out = diff_criteria_state(_resolve(from_version),
                                  _resolve(to_version))
        if not isinstance(from_version, (list, dict)):
            out["from_version"] = from_version
        if not isinstance(to_version, (list, dict)):
            out["to_version"] = to_version
        return out

    diff_criteria = diff_criteria_versions

    def record_plan_version(self, plan: Any, *, note: str = "",
                            actor: str = "",
                            version: int | None = None) -> dict[str, Any]:
        payload = (copy.deepcopy(plan.to_dict())
                   if hasattr(plan, "to_dict") and callable(plan.to_dict)
                   else copy.deepcopy(plan) if isinstance(plan, dict)
                   else {"plan": plan})
        next_v = (int(version) if version is not None
                  else int(self.plan_version or 0) + 1)
        entry = {
            "version": next_v,
            "parent_version": max(0, next_v - 1),
            "plan": payload,
            "content": copy.deepcopy(payload),
            "digest": _version_digest(payload),
            "note": str(note or ""),
            "actor": str(actor or ""),
            "created_at": time.time(),
        }
        for i, existing in enumerate(self.plan_versions):
            if isinstance(existing, dict) \
                    and int(existing.get("version") or 0) == next_v:
                self.plan_versions[i] = entry
                break
        else:
            self.plan_versions.append(entry)
        self.plan_version = max(int(self.plan_version or 0), next_v)
        self.touch()
        return copy.deepcopy(entry)

    update_plan = record_plan_version
    set_plan = record_plan_version

    def list_plan_versions(self) -> list[dict[str, Any]]:
        return [copy.deepcopy(v) for v in self.plan_versions]

    plan_history = list_plan_versions

    def get_plan_version_entry(self, version: Any = None
                               ) -> dict[str, Any] | None:
        if version is None:
            version = self.plan_version
        try:
            want = int(version)
        except (TypeError, ValueError):
            want = None
        for entry in self.plan_versions:
            if isinstance(entry, dict) and want is not None \
                    and int(entry.get("version") or 0) == want:
                return copy.deepcopy(entry)
        return None

    def get_plan_version(self, version: Any = None) -> dict[str, Any]:
        entry = self.get_plan_version_entry(version)
        if entry is None:
            return {}
        payload = entry.get("plan", entry.get("content"))
        return copy.deepcopy(payload) if isinstance(payload, dict) else {}

    def diff_plan_versions(self, from_version: Any = None,
                           to_version: Any = None,
                           **kwargs: Any) -> dict[str, Any]:
        if "v1" in kwargs:
            from_version = kwargs["v1"]
        if "v2" in kwargs:
            to_version = kwargs["v2"]
        if from_version is None and to_version is None:
            if len(self.plan_versions) >= 2:
                from_version = self.plan_versions[-2].get("version")
                to_version = self.plan_versions[-1].get("version")
            else:
                from_version = to_version = self.plan_version
        if to_version is None:
            to_version = self.plan_version
        def _resolve(v):
            if isinstance(v, dict):
                return v.get("plan", v.get("content", v))
            if hasattr(v, "to_dict"):
                return v.to_dict()
            return self.get_plan_version(v)
        try:
            from .campaign_journal import diff_plan_versions as _dpv
            out = _dpv(_resolve(from_version), _resolve(to_version))
        except Exception:  # noqa: BLE001
            out = {"changed": _resolve(from_version) != _resolve(to_version)}
        if not isinstance(from_version, (list, dict)) \
                and not hasattr(from_version, "to_dict"):
            out["from_version"] = from_version
        if not isinstance(to_version, (list, dict)) \
                and not hasattr(to_version, "to_dict"):
            out["to_version"] = to_version
        return out

    diff_plans = diff_plan_versions

    def request_approval(self, item: Any) -> bool:
        """Add a pending approval stamped with the current identity snapshot."""
        value = copy.deepcopy(item)
        if isinstance(value, dict):
            value.setdefault("attempt_id", int(self.attempt_id))
            if self.workspace_revision is not None:
                value.setdefault("workspace_revision",
                                 copy.deepcopy(self.workspace_revision))
            if self.plan_version:
                value.setdefault("plan_version", int(self.plan_version))
            if self.criteria_version:
                value.setdefault("criteria_version",
                                 int(self.criteria_version))
            if self.root_task_id:
                value.setdefault("root_task_id", self.root_task_id)
        before = len(self.pending_approvals)
        self.pending_approvals = _rt_merge_list(self.pending_approvals, [value])
        self.touch()
        return len(self.pending_approvals) != before

    @staticmethod
    def _approval_matches(item: Any, item_or_id: Any) -> bool:
        if _rt_item_key(item) == _rt_item_key(item_or_id):
            return True
        if isinstance(item_or_id, str) and isinstance(item, dict):
            needle = item_or_id.strip()
            if not needle:
                return False
            for key in ("id", "approval_id", "decision_id", "key"):
                if str(item.get(key) or "") == needle:
                    return True
        return False

    def approval_identity_reason(
        self,
        item_or_id: Any,
        *,
        attempt_id: Any = None,
        workspace_revision: Any = None,
        plan_version: Any = None,
        criteria_version: Any = None,
    ) -> str:
        """Return ``""`` when an approval still matches the current identity,
        otherwise a short stale-reason string."""
        item = next((v for v in self.pending_approvals
                     if self._approval_matches(v, item_or_id)), None)
        if item is None and isinstance(item_or_id, dict):
            item = item_or_id
        if item is None:
            item = {}
        sources = [item]
        explicit = {
            "attempt_id": attempt_id,
            "workspace_revision": workspace_revision,
            "plan_version": plan_version,
            "criteria_version": criteria_version,
        }
        sources.append({k: v for k, v in explicit.items() if v is not None})
        for src in sources:
            if not isinstance(src, dict):
                continue
            raw_task = src.get("root_task_id")
            if raw_task and self.root_task_id \
                    and str(raw_task) != str(self.root_task_id):
                return "stale_approval:wrong_root_task"
            raw_attempt = src.get("attempt_id", src.get("attempt"))
            if raw_attempt is not None:
                try:
                    ev_attempt = int(raw_attempt)
                except (TypeError, ValueError):
                    return "stale_approval:malformed_attempt"
                if ev_attempt != int(self.attempt_id):
                    return "stale_approval:attempt_moved_on"
            raw_pv = src.get("plan_version")
            if raw_pv is not None and self.plan_version:
                try:
                    if int(raw_pv) != int(self.plan_version):
                        return "stale_approval:plan_changed"
                except (TypeError, ValueError):
                    return "stale_approval:malformed_plan_version"
            raw_cv = src.get("criteria_version")
            if raw_cv is not None and self.criteria_version:
                try:
                    if int(raw_cv) != int(self.criteria_version):
                        return "stale_approval:criteria_changed"
                except (TypeError, ValueError):
                    return "stale_approval:malformed_criteria_version"
            raw_rev = src.get("workspace_revision",
                              src.get("revision"))
            if raw_rev is not None and self.workspace_revision is not None:
                expected = _rt_norm_revision(self.workspace_revision)
                supplied = _rt_norm_revision(raw_rev)
                if supplied != expected:
                    return "stale_approval:workspace_revision_changed"
        return ""

    def resolve_approval(self, item_or_id: Any, decision: Any = None,
                         *, attempt_id: Any = None,
                         workspace_revision: Any = None,
                         plan_version: Any = None,
                         criteria_version: Any = None) -> bool:
        reason = self.approval_identity_reason(
            item_or_id, attempt_id=attempt_id,
            workspace_revision=workspace_revision,
            plan_version=plan_version, criteria_version=criteria_version)
        if reason:
            return False
        changed = False
        kept: list[Any] = []
        for item in self.pending_approvals:
            if not self._approval_matches(item, item_or_id):
                kept.append(item)
                continue
            changed = True
            record = copy.deepcopy(item)
            if isinstance(record, dict):
                record["decision"] = decision
                record["status"] = "approved" if decision in (
                    True, "approved", "approve", "allow") else "resolved"
                # Keep resolved approvals in decisions/receipts, not pending.
                self.decisions = _rt_merge_list(self.decisions, [record])
        self.pending_approvals = kept
        if changed:
            self.touch()
        return changed

    def approve(self, item_or_id: Any, decision: Any = True, **identity: Any
                ) -> bool:
        return self.resolve_approval(item_or_id, decision, **identity)

    def add_receipt(self, receipt: Any, *, spend: Any = None) -> bool:
        key = _rt_item_key(receipt)
        existing_keys = {_rt_item_key(r) for r in self.receipts}
        is_new = key not in existing_keys
        if is_new:
            self.receipts = _rt_merge_list(self.receipts, [receipt])
        if spend is not None:
            if is_new:
                self.spend = self._add_spend_values(self.spend, spend)
            elif isinstance(spend, dict):
                # Replay of an existing receipt must not add its spend twice.
                pass
        if is_new:
            self.touch()
        return is_new

    @staticmethod
    def _add_spend_values(current: Any, delta: Any) -> Any:
        if isinstance(delta, (int, float)) and not isinstance(delta, bool):
            delta = {"cost_usd": float(delta)}
        if not isinstance(delta, dict):
            return current
        out = _rt_spend_dict(current)
        for key, val in delta.items():
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                old = out.get(key)
                if isinstance(old, (int, float)) and not isinstance(old, bool):
                    if str(key).startswith("max_") or str(key) in (
                            "budget", "limit", "max_cost", "max_minutes"):
                        out[key] = val
                    else:
                        out[key] = old + val
                else:
                    out[key] = val
            else:
                out[key] = copy.deepcopy(val)
        return out

    def add_spend(
        self,
        cost_usd: float = 0.0,
        tokens_in: int = 0,
        tokens_out: int = 0,
        cached_tokens: int = 0,
        elapsed_seconds: float = 0.0,
        *,
        receipt: Any = None,
        receipt_id: str = "",
        **extra: Any,
    ) -> bool:
        """Add a spend increment once; a repeated receipt id/event is ignored."""
        if receipt is not None or receipt_id:
            if receipt is None:
                key = _rt_item_key({"receipt_id": receipt_id})
            else:
                key = str(receipt_id or _rt_item_key(receipt))
            existing = {_rt_item_key(r) for r in self.receipts}
            if key in existing or (receipt is not None and
                                   _rt_item_key(receipt) in existing):
                return False
            payload = copy.deepcopy(receipt) if isinstance(
                receipt, dict) else {
                    "receipt_id": receipt_id if receipt is None else key}
            if receipt_id and "receipt_id" not in payload and "id" not in payload:
                payload["receipt_id"] = receipt_id
            payload.setdefault("cost_usd", float(cost_usd or 0.0))
            payload.setdefault("tokens_in", int(tokens_in or 0))
            payload.setdefault("tokens_out", int(tokens_out or 0))
            self.receipts = _rt_merge_list(self.receipts, [payload])
        delta = {
            "cost_usd": float(cost_usd or 0.0),
            "tokens_in": int(tokens_in or 0),
            "tokens_out": int(tokens_out or 0),
            "cached_tokens": int(cached_tokens or 0),
            "elapsed_seconds": float(elapsed_seconds or 0.0),
            **extra,
        }
        self.spend = self._add_spend_values(self.spend, delta)
        self.touch()
        return True

    def apply_event(self, event: Any) -> bool:
        """Apply one root-task event idempotently (duplicate replay is a no-op)."""
        if not isinstance(event, dict):
            return False
        event_id = str(
            event.get("event_id") or event.get("id") or "").strip()
        if event_id and event_id in self.applied_events:
            return False
        kind = str(event.get("kind") or event.get("type") or "").strip().lower()
        value = event.get("value", event.get("item", event.get("payload")))
        changed = False
        if kind in ("decision", "decide"):
            changed = self.record_decision(value)
        elif kind in ("constraint", "rule"):
            changed = self.record_constraint(value)
        elif kind in ("remaining_work", "todo", "work"):
            changed = self.record_remaining_work(value)
        elif kind in ("failing_check", "failure", "check"):
            changed = self.record_failing_check(value)
        elif kind in ("approval", "pending_approval"):
            changed = self.request_approval(value)
        elif kind in ("approval_resolved", "resolve_approval"):
            ident = {k: event.get(k) for k in (
                "attempt_id", "workspace_revision", "revision",
                "plan_version", "criteria_version") if event.get(k) is not None}
            if isinstance(value, dict):
                for k in ("attempt_id", "workspace_revision", "revision",
                          "plan_version", "criteria_version"):
                    if value.get(k) is not None:
                        ident.setdefault(k, value.get(k))
            changed = self.resolve_approval(
                value, event.get("decision"),
                attempt_id=ident.get("attempt_id"),
                workspace_revision=ident.get("workspace_revision",
                                             ident.get("revision")),
                plan_version=ident.get("plan_version"),
                criteria_version=ident.get("criteria_version"))
        elif kind in ("receipt", "spend"):
            if kind == "receipt":
                changed = self.add_receipt(value, spend=event.get("spend"))
            else:
                changed = self.add_spend(
                    receipt=event.get("receipt"),
                    receipt_id=str(event.get("receipt_id") or ""),
                    cost_usd=float(event.get("cost_usd") or 0.0),
                    tokens_in=int(event.get("tokens_in") or 0),
                    tokens_out=int(event.get("tokens_out") or 0),
                    cached_tokens=int(event.get("cached_tokens") or 0),
                    elapsed_seconds=float(event.get("elapsed_seconds") or 0.0))
        elif kind in ("ownership", "owner"):
            if isinstance(value, dict):
                self.set_ownership(**value)
            elif value is not None:
                self.set_ownership(owner=value)
            changed = True
        elif kind in ("attempt", "attempt_id"):
            try:
                new_attempt = max(1, int(value or 1))
            except (TypeError, ValueError):
                new_attempt = self.attempt_id
            changed = new_attempt != self.attempt_id
            self.attempt_id = new_attempt
        elif kind in ("workspace_revision", "revision"):
            rev = _rt_norm_revision(value)
            changed = rev != self.workspace_revision
            self.workspace_revision = rev
        elif kind in ("objective", "objective_met"):
            obj_id = str(event.get("objective_id") or event.get("requirement_id")
                         or value or "")
            evidence = dict(event.get("evidence") or {})
            if not evidence:
                for key in ("attempt_id", "worktree_path", "worktree",
                            "workspace_revision", "verified", "passed",
                            "status"):
                    if key in event:
                        evidence[key] = event[key]
            changed = self.mark_objective_met(obj_id, evidence)
        elif kind in ("merge", "snapshot"):
            before = self.to_dict()
            self.merge(value if isinstance(value, dict) else event)
            changed = self.to_dict() != before
        if event_id and changed:
            self.applied_events.append(event_id)
        if changed:
            self.touch()
        return changed

    # -- objective evidence gate --------------------------------------------
    def current_worktree(self) -> tuple[str, str]:
        own = self.ownership if isinstance(self.ownership, dict) else {}
        path = (self.worktree_path or own.get("worktree_path")
                or own.get("worktree") or own.get("worktree_dir") or "")
        branch = (self.worktree_branch or own.get("worktree_branch")
                  or own.get("worktree_branch_name") or "")
        return str(path or ""), str(branch or "")

    def evidence_identity_reason(
        self,
        evidence: Any,
        *,
        objective_id: str = "",
    ) -> str:
        """Return ``""`` when evidence belongs to the current attempt/worktree
        and is a passing verification; otherwise a short rejection reason."""
        if not isinstance(evidence, dict):
            return "malformed_evidence"
        ev_obj = str(evidence.get("objective_id")
                     or evidence.get("requirement_id") or "").strip()
        if ev_obj and objective_id and ev_obj != str(objective_id):
            return "wrong_objective"
        ev_task = str(
            evidence.get("root_task_id") or evidence.get("task_id") or "").strip()
        if ev_task and self.root_task_id and ev_task != self.root_task_id:
            return "wrong_root_task"

        raw_attempt = evidence.get("attempt_id", evidence.get("attempt"))
        if raw_attempt is not None:
            try:
                ev_attempt = int(raw_attempt)
            except (TypeError, ValueError):
                return "malformed_attempt"
            if ev_attempt != int(self.attempt_id):
                return "stale_attempt"
        elif int(self.attempt_id or 1) > 1:
            return "missing_attempt"

        cur_path, cur_branch = self.current_worktree()
        raw_wt = evidence.get("worktree")
        if isinstance(raw_wt, dict):
            ev_path = (raw_wt.get("path") or raw_wt.get("worktree_path")
                       or raw_wt.get("path_text") or "")
            ev_branch = (raw_wt.get("branch") or raw_wt.get("worktree_branch")
                         or "")
        else:
            ev_path = (evidence.get("worktree_path")
                       or evidence.get("worktree_dir")
                       or (raw_wt if isinstance(raw_wt, str) else "") or "")
            ev_branch = (evidence.get("worktree_branch")
                         or evidence.get("branch") or "")
        ev_path = str(ev_path or "").strip()
        ev_branch = str(ev_branch or "").strip()
        if cur_path or cur_branch:
            if not ev_path and not ev_branch:
                return "missing_worktree"
            if cur_path and ev_path and _rt_norm_path(cur_path) != _rt_norm_path(ev_path):
                return "wrong_worktree"
            if cur_path and not ev_path and ev_branch:
                return "missing_worktree"
            if cur_branch and ev_branch and cur_branch != ev_branch:
                return "wrong_worktree"
            if cur_branch and not ev_branch and not ev_path:
                return "missing_worktree"
        elif ev_path:
            # A record with no owned worktree cannot claim evidence from one.
            return "wrong_worktree"

        if "workspace_revision" in evidence and self.workspace_revision is not None:
            expected = _rt_norm_revision(self.workspace_revision)
            supplied = _rt_norm_revision(evidence.get("workspace_revision"))
            if supplied != expected:
                return "stale_workspace_revision"

        status = str(evidence.get("status") or evidence.get("result") or "").lower()
        if status in _ROOT_TASK_FAILURE_STATUSES:
            return "evidence_not_passing"
        for key in ("verified", "passed", "ok", "tests_ok", "met", "success"):
            if key in evidence and evidence.get(key) is False:
                return "evidence_not_passing"
        rc = evidence.get("returncode")
        if rc is not None:
            try:
                if int(rc) != 0:
                    return "check_failed"
            except (TypeError, ValueError):
                return "check_failed"
        if evidence.get("blocked") or evidence.get("blocked_reason"):
            return "evidence_blocked"
        if evidence.get("check_failed") or evidence.get("cancelled"):
            return "check_failed"
        if _rt_as_list(evidence.get("failing_checks")):
            return "failing_checks"
        positive = any(evidence.get(k) is True for k in (
            "verified", "passed", "ok", "tests_ok", "met", "success"))
        positive = positive or status in (
            "verified", "passed", "pass", "ok", "met", "success", "complete",
            "completed", "done")
        if not positive:
            return "evidence_not_verified"
        return ""

    def objective_key(self, objective_id: Any = "") -> str:
        key = str(objective_id or "").strip()
        if key:
            return key
        if self.objectives:
            first = self.objectives[0]
            if isinstance(first, dict):
                key = str(first.get("id") or first.get("objective_id")
                          or first.get("text") or "").strip()
            else:
                key = str(first).strip()
        return key or self.objective or "root"

    def is_objective_met(self, objective_id: Any = "") -> bool:
        key = str(objective_id or "").strip()
        if not key:
            return bool(self.met_objectives)
        if key in self.met_objectives:
            return True
        for item in self.objectives:
            if isinstance(item, dict):
                ident = str(item.get("id") or item.get("objective_id")
                            or item.get("text") or "").strip()
                if ident == key and (item.get("met") is True
                                     or str(item.get("status") or "").lower()
                                     in ("met", "complete", "completed", "done")):
                    return True
        return False

    def mark_objective_met(self, objective_id: Any, evidence: Any = None,
                           **fields: Any) -> bool:
        """Mark an objective met only for current-attempt/current-worktree
        passing evidence; stale or wrong-worktree evidence is rejected."""
        if not isinstance(evidence, dict):
            evidence = {} if evidence is None else {"value": evidence}
        if fields:
            evidence = {**evidence, **fields}
        key = self.objective_key(objective_id)
        reason = self.evidence_identity_reason(evidence, objective_id=key)
        if reason:
            return False
        if key not in self.met_objectives:
            self.met_objectives.append(key)
        self.objective_evidence[key] = copy.deepcopy(evidence)
        for item in self.objectives:
            if isinstance(item, dict):
                ident = str(item.get("id") or item.get("objective_id")
                            or item.get("text") or "").strip()
                if ident == key:
                    item["met"] = True
                    item["status"] = "met"
        self.touch()
        return True

    complete_objective = mark_objective_met

    def validate_evidence(self, evidence: Any, objective_id: Any = "") -> bool:
        return not self.evidence_identity_reason(
            evidence, objective_id=str(objective_id or ""))

    def objective_met(self, objective_id: Any = "", evidence: Any = None,
                      **fields: Any) -> bool:
        if evidence is None and not fields:
            return self.is_objective_met(objective_id)
        return self.mark_objective_met(objective_id, evidence, **fields)

    def evaluate_objective(
        self, objective_id: Any = "", evidence: Any = None, **fields: Any
    ) -> dict[str, Any]:
        if isinstance(evidence, dict) and fields:
            evidence = {**evidence, **fields}
        elif evidence is None and fields:
            evidence = dict(fields)
        key = self.objective_key(objective_id)
        reason = self.evidence_identity_reason(evidence, objective_id=key)
        return {
            "objective_id": key,
            "met": not reason and (
                self.is_objective_met(key) or bool(evidence)),
            "reason": reason,
            "already_met": self.is_objective_met(key),
        }


RootTaskState = RootTaskRecord
RootTask = RootTaskRecord


def root_task_from_dict(data: Any = None) -> RootTaskRecord:
    return RootTaskRecord.from_dict(data)


def root_task_to_dict(data: Any = None) -> dict[str, Any]:
    return RootTaskRecord.from_dict(data).to_dict()


def objective_met(record: Any, objective_id: Any = "",
                  evidence: Any = None, **fields: Any) -> bool:
    """Module-level objective gate; with evidence it validates before marking."""
    rec = RootTaskRecord.from_dict(record)
    if evidence is not None or fields:
        return rec.mark_objective_met(objective_id, evidence, **fields)
    return rec.is_objective_met(objective_id)


def evaluate_objective_evidence(record: Any, objective_id: Any = "",
                                evidence: Any = None,
                                **fields: Any) -> dict[str, Any]:
    return RootTaskRecord.from_dict(record).evaluate_objective(
        objective_id, evidence, **fields)


# --------------------------------------------------------------------------- #
# SQL schema
# --------------------------------------------------------------------------- #
_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    project_root TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    mode TEXT NOT NULL DEFAULT 'chat',
    active_branch TEXT NOT NULL DEFAULT 'main',
    head_turn_id TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    folder_name TEXT NOT NULL DEFAULT '',
    tags_json TEXT NOT NULL DEFAULT '[]',
    parent_session_id TEXT NOT NULL DEFAULT '',
    worktree_path TEXT NOT NULL DEFAULT '',
    worktree_status TEXT NOT NULL DEFAULT '',
    status_badge TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS session_folders (
    name TEXT PRIMARY KEY,
    sort_order INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS branches (
    session_id TEXT NOT NULL,
    branch_name TEXT NOT NULL,
    head_turn_id TEXT,
    parent_branch TEXT,
    fork_turn_id TEXT,
    summary TEXT NOT NULL DEFAULT '',
    worktree_path TEXT NOT NULL DEFAULT '',
    worktree_branch TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    checkpoint_id TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    strategy TEXT NOT NULL DEFAULT '',
    attempt_id INTEGER NOT NULL DEFAULT 1,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (session_id, branch_name),
    FOREIGN KEY (session_id) REFERENCES sessions(session_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS turns (
    turn_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    branch_name TEXT NOT NULL,
    parent_turn_id TEXT,
    seq INTEGER NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    model TEXT NOT NULL DEFAULT '',
    profile TEXT NOT NULL DEFAULT '',
    checkpoint_id TEXT NOT NULL DEFAULT '',
    tokens_in INTEGER NOT NULL DEFAULT 0,
    tokens_out INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL NOT NULL DEFAULT 0.0,
    stop_reason TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    FOREIGN KEY (session_id) REFERENCES sessions(session_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_turns_session_branch ON turns(session_id, branch_name, seq);
CREATE INDEX IF NOT EXISTS idx_turns_parent ON turns(parent_turn_id);
CREATE INDEX IF NOT EXISTS idx_sessions_updated ON sessions(updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_sessions_mode_updated
    ON sessions(mode, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_turns_session_seq ON turns(session_id, seq);
CREATE INDEX IF NOT EXISTS idx_turns_role_created ON turns(role, created_at);

CREATE TABLE IF NOT EXISTS compaction_archives (
    archive_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    branch_name TEXT NOT NULL,
    regime TEXT NOT NULL,
    pre_turn_id TEXT,
    tokens_before INTEGER,
    tokens_after INTEGER,
    prefix_hash TEXT,
    archived_messages_json TEXT NOT NULL,
    handoff_brief TEXT NOT NULL,
    created_at REAL NOT NULL,
    root_task_json TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_compaction_archives_session
    ON compaction_archives(session_id, branch_name);

CREATE TABLE IF NOT EXISTS hunk_revisions (
    session_id TEXT NOT NULL DEFAULT '',
    hunk_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    base_revision INTEGER NOT NULL DEFAULT 0,
    file TEXT NOT NULL DEFAULT '',
    before_text TEXT NOT NULL DEFAULT '',
    after_text TEXT NOT NULL DEFAULT '',
    requirement_id TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (session_id, hunk_id, revision)
);
"""


class SessionStore(SQLiteStore):
    """A single SQLite WAL store for sessions, branches and turns.

    Use it as a context manager (``with SessionStore(root) as store:``) or
    call :meth:`close` explicitly, so the connection is released before a
    Windows temp-dir cleanup can hold the ``.db`` / ``.db-wal`` / ``.db-shm``
    files open.
    """

    def __init__(self, root: Path | str | None, *, redact: bool = True,
                 read_only: bool = False) -> None:
        self.redact = bool(redact)
        if root is None:
            self.root: Path | None = None
            from . import instance_paths
            db_path = (instance_paths.user_state_dir()
                       / GLOBAL_SESSIONS_SUBDIR / DB_NAME)
        else:
            self.root = Path(root).resolve()
            db_path = state_dir(self.root, DB_NAME)
        # WP-9004: shared connection hygiene (busy_timeout BEFORE the WAL
        # switch, foreign_keys, secure_delete) via SQLiteStore.
        super().__init__(db_path, read_only=read_only)
        self._fts5_enabled = True
        self._session_columns: set[str] = set()
        if self._read_only:
            # A read-only open runs NO DDL, NO migrations, NO FTS backfill and
            # NO file creation. When the database does not exist at all the
            # store reads as empty (`self.missing`, `self._conn is None`), so
            # `sessions list --all` / search never create an empty
            # `.pedacito/sessions.db` across unrelated repos.
            if self._missing:
                self._fts5_enabled = False
                return
            self._refresh_session_columns()
            self._detect_fts_read_only()
            return
        with self._lock:
            had_schema = self._db_has_existing_schema()
            pre_version = self._read_schema_version() if had_schema else 0
            backup_path: Path | None = None
            if had_schema and pre_version < SCHEMA_VERSION:
                backup_path = self._backup_pre_v5()
            try:
                self._conn.executescript(_SCHEMA_SQL)
                prev = self._conn.execute(
                    "SELECT value FROM schema_meta WHERE key = 'schema_version'"
                ).fetchone()
                try:
                    prev_version = int(prev[0]) if prev else 0
                except (TypeError, ValueError):
                    prev_version = 0
                self._migrate(prev_version)
                self._refresh_session_columns()
                row = self._conn.execute(
                    "SELECT value FROM schema_meta WHERE key = 'schema_version'"
                ).fetchone()
                if row is None or str(row[0]) != str(SCHEMA_VERSION):
                    self._conn.execute(
                        "INSERT OR REPLACE INTO schema_meta(key, value) "
                        "VALUES (?, ?)",
                        ("schema_version", str(SCHEMA_VERSION)))
                # Stamp the user_version marker only when it differs: writing it
                # unconditionally dirties page 1 (bumping the file-change counter)
                # on every open, so a read-only inspection -- `sessions gc
                # --dry-run`, a reopen, anything that opens the store without
                # changing a row -- would alter the DB bytes (DF-022).
                uv = self._conn.execute("PRAGMA user_version").fetchone()[0]
                if int(uv or 0) != USER_VERSION:
                    self._conn.execute(f"PRAGMA user_version = {USER_VERSION}")
                self._conn.commit()
            except BaseException:
                # Any failed upgrade restores the pre-migration backup so the
                # database is never left with half-applied schema changes, and
                # always releases the connection so Windows temp cleanup cannot
                # hit a locked sessions.db after migration failure.
                if backup_path is not None:
                    self._restore_pre_v5(backup_path)
                else:
                    try:
                        self._conn.rollback()
                    except sqlite3.Error:
                        pass
                    try:
                        if self._conn is not None:
                            self._conn.close()
                    except sqlite3.Error:
                        pass
                    self._conn = None
                    self._closed = True
                raise

    def _refresh_session_columns(self) -> None:
        self._session_columns = set()
        if self._conn is None:
            return
        try:
            self._session_columns = {
                str(row[1]) for row in self._conn.execute(
                    "PRAGMA table_info(sessions)").fetchall()
            }
        except sqlite3.Error:
            self._session_columns = set()

    def _has_session_column(self, name: str) -> bool:
        return name in self._session_columns

    def _db_has_existing_schema(self) -> bool:
        try:
            row = self._conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
                " AND name IN ('sessions', 'schema_meta') LIMIT 1"
            ).fetchone()
            return row is not None
        except sqlite3.Error:
            return False

    def _read_schema_version(self) -> int:
        try:
            if self._conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
                " AND name = 'schema_meta'").fetchone() is None:
                return 0
            row = self._conn.execute(
                "SELECT value FROM schema_meta WHERE key = 'schema_version'"
            ).fetchone()
            return int(row[0]) if row else 0
        except (sqlite3.Error, TypeError, ValueError):
            return 0

    def _backup_pre_v5(self) -> Path:
        """Write a 0600 sqlite backup of the DB before schema v5 DDL."""
        backup_path = self._db_path.with_name(self._db_path.name + ".v4.bak")
        tmp_path = backup_path.with_name(backup_path.name + ".tmp")
        try:
            try:
                self._conn.commit()
            except sqlite3.Error:
                pass
            try:
                self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error:
                pass
            dst = sqlite3.connect(str(tmp_path))
            try:
                self._conn.backup(dst)
                dst.commit()
            finally:
                dst.close()
            os.chmod(tmp_path, 0o600)
            from .fileio import _os_replace
            _os_replace(tmp_path, backup_path)
            os.chmod(backup_path, 0o600)
            return backup_path
        finally:
            try:
                if tmp_path.exists():
                    tmp_path.unlink()
            except OSError:
                pass

    def _restore_pre_v5(self, backup_path: Path) -> None:
        """Restore the pre-migration backup after a failed upgrade."""
        try:
            if self._conn is not None:
                self._conn.close()
        except sqlite3.Error:
            pass
        self._conn = None
        for suffix in ("", "-wal", "-shm"):
            path = Path(str(self._db_path) + suffix)
            try:
                if path.exists():
                    path.unlink()
            except OSError:
                pass
        try:
            shutil.copyfile(backup_path, self._db_path)
            os.chmod(self._db_path, 0o600)
            if not self._db_path.exists():
                self._db_path.write_bytes(backup_path.read_bytes())
        except OSError as exc:
            logger.debug("Could not restore pre-v5 session backup: %s", exc)
        self._closed = True

    def _detect_fts_read_only(self) -> None:
        """Whether the existing database carries a usable ``turns_fts``
        (no writes): the table must exist AND this SQLite build must be able
        to query the fts5 module."""
        try:
            row = self._conn.execute(
                "SELECT name FROM sqlite_master"
                " WHERE type = 'table' AND name = 'turns_fts'").fetchone()
            if row is None:
                self._fts5_enabled = False
                return
            self._conn.execute("SELECT rowid FROM turns_fts LIMIT 1").fetchone()
        except sqlite3.Error:
            self._fts5_enabled = False

    # -- lifecycle ---------------------------------------------------------
    # close() / __enter__ / __exit__ are inherited from SQLiteStore.

    # -- schema migration (v1 -> v2) --------------------------------------
    def _migrate(self, prev_version: int) -> None:
        """Idempotent v1 -> v2 upgrade: additive `sessions` columns, lookup
        indexes, and the `turns_fts` FTS5 virtual table + sync triggers.

        Runs inside `self._lock` (and is followed by a single commit in
        `__init__`). If the SQLite build lacks FTS5 the virtual-table probe
        raises `sqlite3.OperationalError`; we catch it, drop any partial FTS
        objects, and flag `self._fts5_enabled = False` so `search()` falls back
        to parameterized `LIKE`."""
        cols = {row[1] for row in
                self._conn.execute("PRAGMA table_info(sessions)").fetchall()}
        self._create_compaction_archives()
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS hunk_revisions ("
            " session_id TEXT NOT NULL DEFAULT '',"
            " hunk_id TEXT NOT NULL, revision INTEGER NOT NULL,"
            " base_revision INTEGER NOT NULL DEFAULT 0,"
            " file TEXT NOT NULL DEFAULT '',"
            " before_text TEXT NOT NULL DEFAULT '',"
            " after_text TEXT NOT NULL DEFAULT '',"
            " requirement_id TEXT NOT NULL DEFAULT '',"
            " reason TEXT NOT NULL DEFAULT '',"
            " status TEXT NOT NULL DEFAULT '',"
            " created_at REAL NOT NULL,"
            " metadata_json TEXT NOT NULL DEFAULT '{}',"
            " PRIMARY KEY (session_id, hunk_id, revision))")
        # WP02: durable staged-review records. Additive and idempotent like
        # hunk_revisions: no SCHEMA_VERSION bump, older stores stay readable.
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS staged_reviews ("
            " session_id TEXT NOT NULL DEFAULT '',"
            " review_id TEXT NOT NULL,"
            " revision INTEGER NOT NULL DEFAULT 1,"
            " status TEXT NOT NULL DEFAULT 'pending',"
            " record_version INTEGER NOT NULL DEFAULT 1,"
            " record_json TEXT NOT NULL DEFAULT '{}',"
            " created_at REAL NOT NULL,"
            " expires_at REAL NOT NULL DEFAULT 0,"
            " updated_at REAL NOT NULL,"
            " decided_at REAL,"
            " PRIMARY KEY (session_id, review_id, revision))")
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_staged_reviews_session"
            " ON staged_reviews(session_id, status, created_at)")
        turn_cols = {row[1] for row in self._conn.execute(
            "PRAGMA table_info(turns)").fetchall()}
        if "stop_reason" not in turn_cols:
            self._conn.execute(
                "ALTER TABLE turns ADD COLUMN"
                " stop_reason TEXT NOT NULL DEFAULT ''")
        branch_cols = {row[1] for row in self._conn.execute(
            "PRAGMA table_info(branches)").fetchall()}
        for name, decl in (
            ("worktree_path", "TEXT NOT NULL DEFAULT ''"),
            ("worktree_branch", "TEXT NOT NULL DEFAULT ''"),
            ("checkpoint_id", "TEXT NOT NULL DEFAULT ''"),
            ("model", "TEXT NOT NULL DEFAULT ''"),
            ("strategy", "TEXT NOT NULL DEFAULT ''"),
            ("attempt_id", "INTEGER NOT NULL DEFAULT 1"),
            ("metadata_json", "TEXT NOT NULL DEFAULT '{}'"),
        ):
            if name not in branch_cols:
                self._conn.execute(
                    f"ALTER TABLE branches ADD COLUMN {name} {decl}")
        arch_cols = {row[1] for row in self._conn.execute(
            "PRAGMA table_info(compaction_archives)").fetchall()}
        if "root_task_json" not in arch_cols:
            self._conn.execute(
                "ALTER TABLE compaction_archives ADD COLUMN"
                " root_task_json TEXT NOT NULL DEFAULT '{}'")
        added_v5_columns = any(
            name not in cols for name in (
                "folder_name", "tags_json", "parent_session_id",
                "worktree_path", "worktree_status", "status_badge",
            )
        )
        for name, decl in (
            ("pinned", "INTEGER NOT NULL DEFAULT 0"),
            ("archived", "INTEGER NOT NULL DEFAULT 0"),
            ("git_branch", "TEXT NOT NULL DEFAULT ''"),
            ("pr_url", "TEXT NOT NULL DEFAULT ''"),
            ("folder_name", "TEXT NOT NULL DEFAULT ''"),
            ("tags_json", "TEXT NOT NULL DEFAULT '[]'"),
            ("parent_session_id", "TEXT NOT NULL DEFAULT ''"),
            ("worktree_path", "TEXT NOT NULL DEFAULT ''"),
            ("worktree_status", "TEXT NOT NULL DEFAULT ''"),
            ("status_badge", "TEXT NOT NULL DEFAULT ''"),
        ):
            if name not in cols:
                self._conn.execute(
                    f"ALTER TABLE sessions ADD COLUMN {name} {decl}")
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS session_folders ("
            " name TEXT PRIMARY KEY,"
            " sort_order INTEGER NOT NULL DEFAULT 0,"
            " created_at REAL NOT NULL DEFAULT 0)")
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_sessions_pinned_updated"
            " ON sessions(pinned DESC, updated_at DESC)")
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_sessions_branch"
            " ON sessions(git_branch)")
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_sessions_archived"
            " ON sessions(archived)")
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_sessions_folder"
            " ON sessions(folder_name)")
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_sessions_parent"
            " ON sessions(parent_session_id)")
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_sessions_worktree"
            " ON sessions(worktree_path)")
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_sessions_status_badge"
            " ON sessions(status_badge)")
        self._backfill_v5(prev_version, columns_added=added_v5_columns)
        try:
            self._create_fts()
            # WP-8102: backfill by row count, not just `prev_version < 2`, so a
            # DB already at `schema_version >= 2` that was opened without FTS5
            # (dropping `turns_fts`) and later reopened with FTS5 enabled gets
            # its pre-existing turns indexed immediately.
            self._backfill_fts()
        except sqlite3.OperationalError:
            self._fts5_enabled = False
            self._drop_fts()

    def _backfill_v5(self, prev_version: int = 0,
                     columns_added: bool = False) -> None:
        """Additive v5 backfills: parent worktree/title linkage (idempotent).

        Parent/worktree scans only run during a real pre-v5 upgrade or when
        the v5 columns were just added (e.g. a partially-upgraded v5 DB), so
        reopening an already-v5 store does not scan all metadata JSON.
        """
        if prev_version >= SCHEMA_VERSION and not columns_added:
            return
        # parent_session_id from metadata parent_store_id / parent_session_id
        rows = self._conn.execute(
            "SELECT session_id, metadata_json FROM sessions"
            " WHERE parent_session_id = ''").fetchall()
        for row in rows:
            sid = str(row["session_id"] or "")
            meta = self._loads(row["metadata_json"])
            parent = str(meta.get("parent_store_id")
                         or meta.get("parent_session_id") or "").strip()
            if not parent or parent == sid:
                continue
            self._conn.execute(
                "UPDATE sessions SET parent_session_id = ?"
                " WHERE session_id = ?",
                (self._redact(parent)[:128], sid))
        # worktree_path from branches.worktree_path when the session has none.
        # Done row-by-row with bound parameters (portable across SQLite
        # versions: no qualified outer UPDATE target inside a subquery).
        wt_rows = self._conn.execute(
            "SELECT s.session_id, s.active_branch FROM sessions s"
            " WHERE s.worktree_path = '' AND EXISTS ("
            " SELECT 1 FROM branches b WHERE b.session_id = s.session_id"
            " AND b.worktree_path <> '')"
        ).fetchall()
        for row in wt_rows:
            sid = str(row["session_id"] or "")
            active_branch = str(row["active_branch"] or "")
            best = self._conn.execute(
                "SELECT b.worktree_path FROM branches b"
                " WHERE b.session_id = ? AND b.worktree_path <> ''"
                " ORDER BY (b.branch_name = ?) DESC, b.created_at ASC"
                " LIMIT 1",
                (sid, active_branch)).fetchone()
            if best is None:
                continue
            wt_path = str(best["worktree_path"] or "")
            if not wt_path:
                continue
            self._conn.execute(
                "UPDATE sessions SET worktree_path = ?,"
                " worktree_status = CASE WHEN worktree_status = ''"
                " THEN 'active' ELSE worktree_status END"
                " WHERE session_id = ?",
                (wt_path, sid))
        self._conn.execute(
            "UPDATE sessions SET worktree_status = 'active'"
            " WHERE worktree_path <> '' AND worktree_status = ''")
        # Clean empty / [REDACTED]-corrupted titles from first user turn
        # during the v4 -> v5 upgrade (never overwrite later explicit titles).
        if prev_version >= SCHEMA_VERSION:
            return
        bad_rows = self._conn.execute(
            "SELECT session_id, title FROM sessions"
            " WHERE trim(title) = '' OR upper(title) LIKE '%[REDACTED]%'"
        ).fetchall()
        for row in bad_rows:
            sid = str(row["session_id"] or "")
            old_title = str(row["title"] or "")
            turn = self._conn.execute(
                "SELECT content FROM turns WHERE session_id = ?"
                " AND role = 'user' ORDER BY seq ASC, rowid ASC LIMIT 1",
                (sid,)).fetchone()
            src = str(turn["content"]) if turn is not None else ""
            fallback = clean_session_title(old_title, max_len=0)
            if not fallback:
                fallback = "Session"
            candidate = (derive_session_title(self._redact(src),
                                              fallback=fallback, max_len=48)
                         if src else derive_session_title(
                             fallback, fallback="Session", max_len=48))
            candidate = derive_session_title(candidate, fallback="Session",
                                             max_len=48)
            if candidate != old_title:
                self._conn.execute(
                    "UPDATE sessions SET title = ? WHERE session_id = ?",
                    (candidate, sid))

    def _backfill_fts(self) -> int:
        """Populate ``turns_fts`` from any ``turns`` rows that predate the FTS
        index. Idempotent and cheap: returns 0 once the FTS table already
        covers every turn. Degrades cleanly (0) on a schema-drifted FTS table
        or a SQLite build without FTS5."""
        if not self._fts5_enabled:
            return 0
        try:
            total = int(self._conn.execute(
                "SELECT COUNT(*) FROM turns").fetchone()[0])
            if not total:
                return 0
            fts = int(self._conn.execute(
                "SELECT COUNT(*) FROM turns_fts").fetchone()[0])
            if fts >= total:
                return 0
            self._conn.execute("DELETE FROM turns_fts")
            cur = self._conn.execute(
                "INSERT INTO turns_fts(rowid, session_id, turn_id, role,"
                " content)"
                " SELECT rowid, session_id, turn_id, role, content FROM turns")
            return int(cur.rowcount)
        except (sqlite3.OperationalError, sqlite3.DatabaseError):
            return 0

    def _create_compaction_archives(self) -> None:
        """Idempotent v3 table + index (also covered by ``_SCHEMA_SQL``)."""
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS compaction_archives ("
            " archive_id TEXT PRIMARY KEY,"
            " session_id TEXT NOT NULL,"
            " branch_name TEXT NOT NULL,"
            " regime TEXT NOT NULL,"
            " pre_turn_id TEXT,"
            " tokens_before INTEGER,"
            " tokens_after INTEGER,"
            " prefix_hash TEXT,"
            " archived_messages_json TEXT NOT NULL,"
            " handoff_brief TEXT NOT NULL,"
            " created_at REAL NOT NULL,"
            " root_task_json TEXT NOT NULL DEFAULT '{}')")
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_compaction_archives_session"
            " ON compaction_archives(session_id, branch_name)")

    def _create_fts(self) -> None:
        self._conn.execute(
            "CREATE VIRTUAL TABLE IF NOT EXISTS turns_fts USING fts5("
            "session_id UNINDEXED, turn_id UNINDEXED, role UNINDEXED, content,"
            " tokenize='unicode61')")
        self._conn.execute(
            "CREATE TRIGGER IF NOT EXISTS trg_turns_ai AFTER INSERT ON turns"
            " BEGIN"
            " INSERT INTO turns_fts(rowid, session_id, turn_id, role, content)"
            " VALUES (new.rowid, new.session_id, new.turn_id, new.role,"
            " new.content); END")
        # `turns_fts` is an internal-content FTS5 table, so rows are removed
        # with a plain `DELETE ... WHERE rowid = ...` (the FTS5 `'delete'`
        # special command is only legal for external-content/contentless
        # tables and would raise `SQL logic error`).
        self._conn.execute(
            "CREATE TRIGGER IF NOT EXISTS trg_turns_ad AFTER DELETE ON turns"
            " BEGIN"
            " DELETE FROM turns_fts WHERE rowid = old.rowid; END")
        self._conn.execute(
            "CREATE TRIGGER IF NOT EXISTS trg_turns_au AFTER UPDATE ON turns"
            " BEGIN"
            " DELETE FROM turns_fts WHERE rowid = old.rowid;"
            " INSERT INTO turns_fts(rowid, session_id, turn_id, role, content)"
            " VALUES (new.rowid, new.session_id, new.turn_id, new.role,"
            " new.content); END")

    def _drop_fts(self) -> None:
        for trig in ("trg_turns_au", "trg_turns_ad", "trg_turns_ai"):
            try:
                self._conn.execute(f"DROP TRIGGER IF EXISTS {trig}")
            except sqlite3.OperationalError:
                pass
        try:
            self._conn.execute("DROP TABLE IF EXISTS turns_fts")
        except sqlite3.OperationalError:
            pass

    # Structural path fields persisted in local session/root-task metadata must
    # survive round-trips (while still redacting any secrets inside them).
    _PATH_PRESERVING_KEYS = frozenset({
        "worktree_path",
        "worktree_dir",
        "worktree",
        "project_root",
        "root_path",
        "repo_root",
    })

    # -- helpers -----------------------------------------------------------
    def _redact(self, text: str, *, redact_paths: bool = False) -> str:
        if not text:
            return text
        if not self.redact:
            return text
        return self._redact_always(text, redact_paths=redact_paths)

    @staticmethod
    def _redact_always(text: str, *, redact_paths: bool = False) -> str:
        """`safety.redact` + `security.redact_secrets_in_text`, never skipped.

        A distilled summary handed to another model is a new egress point, so
        it is redacted even when a store was opened with `redact=False`.
        """
        if not text:
            return text
        from . import safety, security
        try:
            out = security.redact_secrets_in_text(safety.redact(text))
            return safety.redact_private_paths(out) if redact_paths else out
        except (ImportError, OSError, ValueError, TypeError, RuntimeError) as exc:
            logger.debug("Full session-store redaction failed: %s", exc)
            try:
                out = safety.redact(text)
                return safety.redact_private_paths(out) if redact_paths else out
            except (OSError, ValueError, TypeError, RuntimeError) as fallback_exc:
                logger.debug("Fallback session-store redaction failed: %s", fallback_exc)
                return text

    def _redact_data(self, value: Any, *, redact_paths: bool = False) -> Any:
        """Recursively redact every string in a JSON-ish value (BUG-5105).

        `metadata` is free-form caller data (tool payloads, handoff notes), so
        a secret can hide in a nested dict or list; redact the leaves, never
        only `str(metadata)` (which would double-escape JSON and defeat the
        patterns)."""
        if not self.redact:
            return value
        if isinstance(value, str):
            return self._redact(value, redact_paths=redact_paths)
        if isinstance(value, dict):
            out = {}
            for k, v in value.items():
                rk = self._redact(k) if isinstance(k, str) else k
                keep_path = (not redact_paths) or (
                    isinstance(k, str) and k in self._PATH_PRESERVING_KEYS
                )
                out[rk] = self._redact_data(v, redact_paths=not keep_path)
            return out
        if isinstance(value, (list, tuple)):
            return [self._redact_data(v, redact_paths=redact_paths) for v in value]
        if isinstance(value, set):
            return [self._redact_data(v, redact_paths=redact_paths) for v in value]
        return value

    def _redact_json(self, data: dict | None) -> str:
        """Serialised, redacted `metadata_json` (BUG-5105)."""
        if not isinstance(data, dict):
            data = {}
        return self._dumps(self._redact_data(data))

    @staticmethod
    def _loads(raw: str | None) -> dict:
        try:
            data = json.loads(raw or "{}")
            return data if isinstance(data, dict) else {}
        except (ValueError, TypeError):
            return {}

    @staticmethod
    def _dumps(data: dict | None) -> str:
        try:
            return json.dumps(data or {}, ensure_ascii=False)
        except (TypeError, ValueError):
            return "{}"

    @staticmethod
    def _parse_tags(raw: Any) -> tuple[str, ...]:
        """Parse a tags JSON column / sequence into a normalized tuple."""
        if raw is None:
            return ()
        if isinstance(raw, (list, tuple, set)):
            values = list(raw)
        else:
            text = str(raw).strip()
            if not text:
                return ()
            try:
                parsed = json.loads(text)
                values = parsed if isinstance(parsed, list) else [parsed]
            except (ValueError, TypeError):
                return ()
        out: list[str] = []
        seen: set[str] = set()
        for item in values:
            tag = " ".join(str(item or "").split()).strip()
            if not tag:
                continue
            tag = tag[:40]
            key = tag.casefold()
            if key in seen:
                continue
            seen.add(key)
            out.append(tag)
            if len(out) >= 32:
                break
        return tuple(out)

    @staticmethod
    def _session_from_row(row: sqlite3.Row | None) -> SessionRecord | None:
        if row is None:
            return None
        keys = set(row.keys())
        tags = SessionStore._parse_tags(
            row["tags_json"] if "tags_json" in keys else "[]")
        return SessionRecord(
            session_id=str(row["session_id"]),
            project_root=str(row["project_root"]),
            title=str(row["title"]),
            mode=str(row["mode"]),
            active_branch=str(row["active_branch"]),
            head_turn_id=str(row["head_turn_id"]) if row["head_turn_id"] else None,
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
            metadata=SessionStore._loads(
                row["metadata_json"] if "metadata_json" in keys else "{}"),
            pinned=bool(row["pinned"]) if "pinned" in keys else False,
            archived=bool(row["archived"]) if "archived" in keys else False,
            git_branch=str(row["git_branch"]) if "git_branch" in keys else "",
            pr_url=str(row["pr_url"]) if "pr_url" in keys else "",
            folder_name=(str(row["folder_name"] or "")
                         if "folder_name" in keys else ""),
            tags=tags,
            parent_session_id=(str(row["parent_session_id"] or "")
                               if "parent_session_id" in keys else ""),
            worktree_path=(str(row["worktree_path"] or "")
                           if "worktree_path" in keys else ""),
            worktree_status=(str(row["worktree_status"] or "")
                             if "worktree_status" in keys else ""),
            status_badge=(str(row["status_badge"] or "")
                          if "status_badge" in keys else ""),
        )

    @staticmethod
    def _branch_from_row(row: sqlite3.Row | None) -> BranchRecord | None:
        if row is None:
            return None
        keys = set(row.keys())
        meta: dict[str, Any] = {}
        raw_meta = row["metadata_json"] if "metadata_json" in keys else "{}"
        if raw_meta:
            try:
                parsed = json.loads(raw_meta)
                if isinstance(parsed, dict):
                    meta = parsed
            except (TypeError, ValueError):
                meta = {}
        try:
            attempt_id = max(1, int(row["attempt_id"])) \
                if "attempt_id" in keys else 1
        except (TypeError, ValueError):
            attempt_id = 1
        return BranchRecord(
            session_id=str(row["session_id"]),
            branch_name=str(row["branch_name"]),
            head_turn_id=str(row["head_turn_id"]) if row["head_turn_id"] else None,
            parent_branch=str(row["parent_branch"]) if row["parent_branch"] else None,
            fork_turn_id=str(row["fork_turn_id"]) if row["fork_turn_id"] else None,
            summary=str(row["summary"]),
            worktree_path=str(row["worktree_path"]),
            worktree_branch=str(row["worktree_branch"]),
            created_at=float(row["created_at"]),
            checkpoint_id=(str(row["checkpoint_id"] or "")
                           if "checkpoint_id" in keys else ""),
            model=str(row["model"] or "") if "model" in keys else "",
            strategy=(str(row["strategy"] or "")
                      if "strategy" in keys else ""),
            attempt_id=attempt_id,
            metadata=meta,
        )

    @staticmethod
    def _turn_from_row(row: sqlite3.Row | None) -> TurnNode | None:
        if row is None:
            return None
        keys = set(row.keys())
        meta = SessionStore._loads(
            row["metadata_json"] if "metadata_json" in keys else "{}")
        stop_reason = ""
        if "stop_reason" in keys:
            stop_reason = str(row["stop_reason"] or "")
        if not stop_reason and isinstance(meta, dict):
            stop_reason = str(meta.get("stop_reason") or "")
        return TurnNode(
            turn_id=str(row["turn_id"]),
            session_id=str(row["session_id"]),
            branch_name=str(row["branch_name"]),
            parent_turn_id=str(row["parent_turn_id"]) if row["parent_turn_id"] else None,
            seq=int(row["seq"]),
            role=str(row["role"]),
            content=str(row["content"]),
            model=str(row["model"]),
            profile=str(row["profile"]),
            checkpoint_id=str(row["checkpoint_id"]),
            tokens_in=int(row["tokens_in"]),
            tokens_out=int(row["tokens_out"]),
            cost_usd=float(row["cost_usd"]),
            stop_reason=stop_reason,
            created_at=float(row["created_at"]),
            metadata=meta,
        )

    # -- session lifecycle -------------------------------------------------
    def create_session(self, *, title: str = "", mode: str = "chat",
                       session_id: str | None = None,
                       metadata: dict | None = None,
                       git_branch: str = "", pr_url: str = "",
                       pinned: bool = False) -> SessionRecord:
        mode = str(mode or "chat").strip() or "chat"
        if mode not in SESSION_MODES:
            mode = "chat"
        sid = str(session_id or "").strip() or new_session_id()
        root_posix = "" if self.root is None else self.root.as_posix()
        now = _now()
        meta_raw = metadata if isinstance(metadata, dict) else {}
        raw_title = str(title or "").strip()
        if raw_title:
            if "\n" in raw_title or "\r" in raw_title:
                raw_title = " ".join(raw_title.split())
            title_clean = self._redact(raw_title)
        else:
            title_clean = ""
            for key in ("task", "brief", "prompt"):
                value = meta_raw.get(key)
                if isinstance(value, str) and value.strip():
                    title_clean = derive_session_title(
                        self._redact(value), fallback="", max_len=48)
                    break
        branch = str(git_branch or "").strip()
        # Best-effort current-branch detection (outside `self._lock`: git is a
        # subprocess and must never run while the store lock is held).
        if not branch and self.root is not None:
            branch = self._detect_git_branch()
        pr = self._redact(str(pr_url or "").strip())
        parent_sid = self._redact(str(
            meta_raw.get("parent_store_id")
            or meta_raw.get("parent_session_id") or "").strip())[:128]
        if parent_sid == sid:
            parent_sid = ""
        worktree_path = str(meta_raw.get("worktree_path") or "").strip()[:2048]
        worktree_status = "active" if worktree_path else ""
        with self.write_transaction():
            self._create_session_tx(
                sid, root_posix, title_clean, mode, branch, pr,
                now, self._redact_json(metadata), pinned,
                parent_session_id=parent_sid,
                worktree_path=worktree_path,
                worktree_status=worktree_status)
        return self.get_session(sid)  # type: ignore[return-value]

    def _create_session_tx(self, sid: str, root_posix: str, title: str,
                           mode: str, branch: str, pr: str, now: float,
                           metadata_json: str, pinned: bool, *,
                           folder_name: str = "", tags_json: str = "[]",
                           parent_session_id: str = "",
                           worktree_path: str = "",
                           worktree_status: str = "",
                           status_badge: str = "") -> None:
        """INSERT the session + default branch rows (caller holds a
        ``write_transaction``)."""
        self._conn.execute(
            "INSERT OR IGNORE INTO sessions"
            "(session_id, project_root, title, mode, active_branch,"
            " head_turn_id, created_at, updated_at, metadata_json,"
            " pinned, archived, git_branch, pr_url, folder_name, tags_json,"
            " parent_session_id, worktree_path, worktree_status, status_badge)"
            " VALUES (?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?)",
            (sid, root_posix, title, mode, _DEFAULT_BRANCH, now, now,
             metadata_json, 1 if pinned else 0, branch, pr, folder_name,
             tags_json, parent_session_id, worktree_path, worktree_status,
             status_badge))
        self._conn.execute(
            "INSERT OR IGNORE INTO branches"
            "(session_id, branch_name, head_turn_id, parent_branch,"
            " fork_turn_id, summary, worktree_path, worktree_branch,"
            " created_at)"
            " VALUES (?, ?, NULL, NULL, NULL, '', '', '', ?)",
            (sid, _DEFAULT_BRANCH, now))

    def _detect_git_branch(self) -> str:
        """Current git branch of `self.root` ('' when not a repo or git is
        unavailable). Never raises."""
        try:
            from . import gitinfo
            if gitinfo.is_repo(self.root):
                return str(gitinfo.status(self.root).get("branch") or "")
        except (OSError, ValueError, TypeError, RuntimeError, AttributeError) as exc:
            logger.debug("Could not read current session branch: %s", exc)
            pass
        return ""

    def get_session(self, session_id: str) -> SessionRecord | None:
        sid = str(session_id or "").strip()
        if not sid or self._missing:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM sessions WHERE session_id = ?", (sid,)).fetchone()
            # Allow a unique prefix, like `checkpoints.resolve_id`.
            if row is None:
                rows = self._conn.execute(
                    "SELECT * FROM sessions WHERE session_id LIKE ?",
                    (sid + "%",)).fetchall()
                if len(rows) == 1:
                    row = rows[0]
            return self._session_from_row(row)

    def latest_session(self, *, mode: str = "") -> SessionRecord | None:
        mode = str(mode or "").strip()
        if self._missing:
            return None
        with self._lock:
            if mode:
                row = self._conn.execute(
                    "SELECT * FROM sessions WHERE mode = ?"
                    " ORDER BY updated_at DESC, rowid DESC LIMIT 1", (mode,)).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT * FROM sessions"
                    " ORDER BY updated_at DESC, rowid DESC LIMIT 1").fetchone()
            return self._session_from_row(row)

    def list_sessions(self, *, limit: int = 20, mode: str = "",
                      include_archived: bool = False, pinned_only: bool = False,
                      git_branch: str = "", pr_url: str = "",
                      folder: str | None = None, tag: str = "",
                      model: str = "",
                      parent_session_id: str | None = None,
                      include_children: bool = True) -> list[SessionRecord]:
        """Sessions ordered by ``pinned DESC, updated_at DESC, rowid DESC``.

        Additive v5 filters: ``folder`` (``""`` means unfiled; ``None`` = no
        filter), ``tag``, ``model`` and ``parent_session_id``. Missing v5
        columns on a read-only v4 database are tolerated.
        """
        limit = max(0, int(limit or 20))
        mode = str(mode or "").strip()
        branch = str(git_branch or "").strip()
        pr = str(pr_url or "").strip()
        tag_filter = self._clean_tag(tag).casefold() if str(tag or "").strip() else ""
        model_filter = str(model or "").strip().casefold()
        where: list[str] = []
        params: list[Any] = []
        if mode:
            where.append("mode = ?")
            params.append(mode)
        if not include_archived:
            where.append("archived = 0")
        if pinned_only:
            where.append("pinned = 1")
        if branch:
            where.append("git_branch = ?")
            params.append(branch)
        if pr:
            where.append("pr_url = ?")
            params.append(pr)
        if folder is not None:
            wanted_folder = self._clean_folder_name(folder)
            if self._has_session_column("folder_name"):
                where.append("folder_name = ?")
                params.append(wanted_folder)
            elif wanted_folder:
                return []
        if parent_session_id is not None:
            wanted_parent = str(parent_session_id or "").strip()
            if self._has_session_column("parent_session_id"):
                where.append("parent_session_id = ?")
                params.append(wanted_parent)
            elif wanted_parent:
                return []
        if not include_children and self._has_session_column("parent_session_id"):
            where.append("(parent_session_id = '' OR parent_session_id IS NULL)")
        if tag_filter and not self._has_session_column("tags_json"):
            return []
        if model_filter and self._missing:
            return []
        sql = "SELECT * FROM sessions"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY pinned DESC, updated_at DESC, rowid DESC"
        defer_limit = bool(tag_filter or model_filter)
        if not defer_limit:
            sql += " LIMIT ?"
            params.append(limit)
        elif self._conn is not None:
            sql += " LIMIT ?"
            params.append(100000)
        if self._missing:
            return []
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        records = [s for s in (self._session_from_row(r) for r in rows)
                   if s is not None]
        if tag_filter:
            records = [
                s for s in records
                if tag_filter in {t.casefold() for t in s.tags}
            ]
        if model_filter:
            stats = self.session_stats([s.session_id for s in records])
            records = [
                s for s in records
                if self._model_matches(
                    ((stats.get(s.session_id) or {}).get("model")
                     or str(s.metadata.get("model") or "")),
                    model_filter)
            ]
        if defer_limit:
            records = records[:limit]
        return records

    def _model_matches(self, model: str, wanted: str) -> bool:
        candidate = str(model or "").strip().casefold()
        needle = str(wanted or "").strip().casefold()
        if not needle:
            return True
        if not candidate:
            return False
        if needle in candidate:
            return True
        short = short_model_tag(model).casefold()
        return bool(short and (needle in short or short in needle))

    def _clean_folder_name(self, value: Any) -> str:
        text = " ".join(str(value or "").split()).strip()
        if not text:
            return ""
        text = self._redact(text)
        text = _strip_redaction_markers(text)
        return text[:64].strip()

    def _clean_tag(self, value: Any) -> str:
        text = " ".join(str(value or "").split()).strip()
        if not text:
            return ""
        text = self._redact(text)
        text = _strip_redaction_markers(text)
        return text[:40].strip()

    def _clean_tags(self, tags: Any) -> tuple[str, ...]:
        if isinstance(tags, str):
            values: list[Any] = [tags]
        elif isinstance(tags, (list, tuple, set)):
            values = list(tags)
        else:
            values = []
        out: list[str] = []
        seen: set[str] = set()
        for value in values:
            tag = self._clean_tag(value)
            if not tag:
                continue
            key = tag.casefold()
            if key in seen:
                continue
            seen.add(key)
            out.append(tag)
            if len(out) >= 32:
                break
        return tuple(out)

    def _tag_values(self, session_id: str) -> tuple[str, ...]:
        sid = str(session_id or "").strip()
        if not sid or self._missing or not self._has_session_column("tags_json"):
            return ()
        with self._lock:
            row = self._conn.execute(
                "SELECT tags_json FROM sessions WHERE session_id = ?",
                (sid,)).fetchone()
        if row is None:
            return ()
        return self._parse_tags(row["tags_json"])

    # -- v5 organization: folders, tags, parent/worktree/status, bulk -------
    def set_folder(self, session_id: str, folder_name: str | None
                   ) -> SessionRecord | None:
        sid = str(session_id or "").strip()
        if not sid:
            return None
        folder = self._clean_folder_name(folder_name)
        with self.write_transaction():
            cur = self._conn.execute(
                "UPDATE sessions SET folder_name = ?, updated_at = ?"
                " WHERE session_id = ?", (folder, _now(), sid))
            if not cur.rowcount:
                return None
            if folder:
                row = self._conn.execute(
                    "SELECT COALESCE(MAX(sort_order), 0) AS m"
                    " FROM session_folders").fetchone()
                next_order = int(row["m"] or 0) + 1 if row else 1
                self._conn.execute(
                    "INSERT OR IGNORE INTO session_folders"
                    "(name, sort_order, created_at) VALUES (?, ?, ?)",
                    (folder, next_order, _now()))
        return self.get_session(sid)

    def _folder_names_locked(self) -> list[str]:
        names: list[str] = []
        try:
            rows = self._conn.execute(
                "SELECT name FROM session_folders"
                " ORDER BY sort_order ASC, name COLLATE NOCASE ASC").fetchall()
            names = [str(r["name"]) for r in rows if str(r["name"] or "")]
        except sqlite3.Error:
            names = []
        if self._has_session_column("folder_name"):
            try:
                rows = self._conn.execute(
                    "SELECT DISTINCT folder_name FROM sessions"
                    " WHERE folder_name <> ''"
                    " ORDER BY folder_name COLLATE NOCASE ASC").fetchall()
                for r in rows:
                    name = str(r["folder_name"])
                    if name and name not in names:
                        names.append(name)
            except sqlite3.Error:
                pass
        return names

    def list_folders(self) -> list[str]:
        if self._missing:
            return []
        with self._lock:
            return self._folder_names_locked()

    def folder_counts(self) -> list[dict[str, Any]]:
        if self._missing:
            return []
        names: list[str] = []
        counts: dict[str, int] = {}
        with self._lock:
            names = self._folder_names_locked()
            if self._has_session_column("folder_name"):
                try:
                    rows = self._conn.execute(
                        "SELECT folder_name, COUNT(*) AS n FROM sessions"
                        " WHERE folder_name <> '' GROUP BY folder_name"
                    ).fetchall()
                    counts = {str(r["folder_name"]): int(r["n"]) for r in rows}
                except sqlite3.Error:
                    counts = {}
        return [{"name": name, "count": int(counts.get(name, 0))}
                for name in names]

    def create_folder(self, name: str) -> bool:
        folder = self._clean_folder_name(name)
        if not folder or self._missing:
            return False
        with self.write_transaction():
            row = self._conn.execute(
                "SELECT COALESCE(MAX(sort_order), 0) AS m"
                " FROM session_folders").fetchone()
            next_order = int(row["m"] or 0) + 1 if row else 1
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO session_folders"
                "(name, sort_order, created_at) VALUES (?, ?, ?)",
                (folder, next_order, _now()))
        return bool(cur.rowcount) or folder in self.list_folders()

    def rename_folder(self, old: str, new: str) -> bool:
        old_name = self._clean_folder_name(old)
        new_name = self._clean_folder_name(new)
        if not old_name or not new_name or self._missing:
            return False
        if old_name == new_name:
            return old_name in self.list_folders()
        with self.write_transaction():
            row = self._conn.execute(
                "SELECT sort_order, created_at FROM session_folders"
                " WHERE name = ?", (old_name,)).fetchone()
            moved = 0
            if self._has_session_column("folder_name"):
                cur = self._conn.execute(
                    "UPDATE sessions SET folder_name = ?, updated_at = ?"
                    " WHERE folder_name = ?", (new_name, _now(), old_name))
                moved = int(cur.rowcount or 0)
            if row is None and not moved:
                return False
            if row is not None:
                self._conn.execute(
                    "DELETE FROM session_folders WHERE name = ?", (old_name,))
            self._conn.execute(
                "INSERT OR IGNORE INTO session_folders"
                "(name, sort_order, created_at) VALUES (?, ?, ?)",
                (new_name,
                 int(row["sort_order"]) if row is not None else 0,
                 float(row["created_at"]) if row is not None else _now()))
        return True

    def delete_folder(self, name: str) -> bool:
        folder = self._clean_folder_name(name)
        if not folder or self._missing:
            return False
        with self.write_transaction():
            cur = self._conn.execute(
                "DELETE FROM session_folders WHERE name = ?", (folder,))
            deleted_row = bool(cur.rowcount)
            cleared = 0
            if self._has_session_column("folder_name"):
                cur2 = self._conn.execute(
                    "UPDATE sessions SET folder_name = '', updated_at = ?"
                    " WHERE folder_name = ?", (_now(), folder))
                cleared = int(cur2.rowcount or 0)
        return deleted_row or bool(cleared)

    def set_tags(self, session_id: str, tags: Any) -> SessionRecord | None:
        sid = str(session_id or "").strip()
        if not sid:
            return None
        clean = self._clean_tags(tags)
        tags_json = json.dumps(list(clean), ensure_ascii=False)
        with self.write_transaction():
            cur = self._conn.execute(
                "UPDATE sessions SET tags_json = ?, updated_at = ?"
                " WHERE session_id = ?", (tags_json, _now(), sid))
            if not cur.rowcount:
                return None
        return self.get_session(sid)

    def add_tags(self, session_id: str, tags: Any) -> SessionRecord | None:
        sid = str(session_id or "").strip()
        if not sid:
            return None
        with self.write_transaction():
            row = self._conn.execute(
                "SELECT tags_json FROM sessions WHERE session_id = ?",
                (sid,)).fetchone()
            if row is None:
                return None
            existing = list(self._parse_tags(row["tags_json"]))
            merged = self._clean_tags([*existing, *list(
                (tags if isinstance(tags, (list, tuple, set)) else [tags]))])
            self._conn.execute(
                "UPDATE sessions SET tags_json = ?, updated_at = ?"
                " WHERE session_id = ?",
                (json.dumps(list(merged), ensure_ascii=False), _now(), sid))
        return self.get_session(sid)

    def remove_tags(self, session_id: str, tags: Any) -> SessionRecord | None:
        sid = str(session_id or "").strip()
        if not sid:
            return None
        remove_vals = self._clean_tags(tags)
        remove_keys = {t.casefold() for t in remove_vals}
        with self.write_transaction():
            row = self._conn.execute(
                "SELECT tags_json FROM sessions WHERE session_id = ?",
                (sid,)).fetchone()
            if row is None:
                return None
            existing = self._parse_tags(row["tags_json"])
            kept = [t for t in existing if t.casefold() not in remove_keys]
            self._conn.execute(
                "UPDATE sessions SET tags_json = ?, updated_at = ?"
                " WHERE session_id = ?",
                (json.dumps(list(kept), ensure_ascii=False), _now(), sid))
        return self.get_session(sid)

    def set_parent_session(self, session_id: str,
                           parent_session_id: str | None
                           ) -> SessionRecord | None:
        sid = str(session_id or "").strip()
        if not sid or self._missing:
            return None
        parent = str(parent_session_id or "").strip()
        if parent:
            parent = self._redact(parent)[:128].strip()
        if parent == sid:
            parent = ""
        # Reject cycles (bounded walk up the parent chain).
        if parent:
            with self._lock:
                seen = {sid}
                cur = parent
                for _ in range(64):
                    if cur in seen:
                        parent = ""
                        break
                    seen.add(cur)
                    row = self._conn.execute(
                        "SELECT parent_session_id FROM sessions"
                        " WHERE session_id = ?", (cur,)).fetchone()
                    if row is None:
                        break
                    cur = str(row["parent_session_id"] or "").strip()
                    if not cur:
                        break
        with self.write_transaction():
            cur = self._conn.execute(
                "UPDATE sessions SET parent_session_id = ?, updated_at = ?"
                " WHERE session_id = ?", (parent, _now(), sid))
            if not cur.rowcount:
                return None
        return self.get_session(sid)

    def set_worktree(self, session_id: str, path: str,
                     status: str = "active") -> SessionRecord | None:
        sid = str(session_id or "").strip()
        if not sid:
            return None
        wt_path = str(path or "").strip().replace("\x00", "")[:2048]
        if wt_path:
            wt_path = self._redact(wt_path)
        status_raw = " ".join(self._redact(str(status or "")).split()).lower()
        status_val = status_raw[:32]
        if not wt_path and status_val == "active":
            status_val = ""
        with self.write_transaction():
            cur = self._conn.execute(
                "UPDATE sessions SET worktree_path = ?, worktree_status = ?,"
                " updated_at = ? WHERE session_id = ?",
                (wt_path, status_val, _now(), sid))
            if not cur.rowcount:
                return None
        return self.get_session(sid)

    def set_status_badge(self, session_id: str, badge: str
                         ) -> SessionRecord | None:
        sid = str(session_id or "").strip()
        if not sid:
            return None
        clean = " ".join(str(badge or "").split()).strip()
        if clean:
            clean = _strip_redaction_markers(self._redact(clean))[:40]
        with self.write_transaction():
            cur = self._conn.execute(
                "UPDATE sessions SET status_badge = ?, updated_at = ?"
                " WHERE session_id = ?", (clean, _now(), sid))
            if not cur.rowcount:
                return None
        return self.get_session(sid)

    def bulk_action(self, session_ids: Any, action: str,
                    **kw: Any) -> dict[str, Any]:
        """Bulk archive/unarchive/pin/unpin/delete/folder/tag/untag."""
        act = str(action or "").strip().lower()
        aliases = {
            "unpin": "unpin", "pin": "pin",
            "archive": "archive", "unarchive": "unarchive",
            "delete": "delete", "remove": "delete",
            "folder": "folder", "move": "folder",
            "tag": "tag", "add_tag": "tag", "tags": "tag",
            "untag": "untag", "remove_tag": "untag",
        }
        canonical = aliases.get(act)
        if canonical is None:
            raise ValueError(f"unknown bulk action {action!r}")
        if isinstance(session_ids, str):
            raw_ids = [session_ids]
        elif isinstance(session_ids, (list, tuple, set)):
            raw_ids = list(session_ids)
        else:
            raw_ids = []
        ids: list[str] = []
        seen: set[str] = set()
        for value in raw_ids:
            sid = str(value or "").strip()
            if sid and sid not in seen:
                seen.add(sid)
                ids.append(sid)
        updated: list[str] = []
        deleted_ids: list[str] = []
        missing: list[str] = []
        if self._missing:
            return {"ok": True, "action": canonical, "updated": 0,
                    "deleted": 0, "count": 0, "session_ids": [],
                    "ids": [], "missing": ids}
        folder = kw.get("folder")
        if folder is None:
            folder = kw.get("folder_name", "")
        tags_arg = kw.get("tags")
        if tags_arg is None:
            tags_arg = kw.get("tag", [])
        for sid in ids:
            rec = self.get_session(sid)
            if rec is None:
                missing.append(sid)
                continue
            sid_exact = rec.session_id
            if canonical == "archive":
                ok = self.set_archived(sid_exact, True) is not None
            elif canonical == "unarchive":
                ok = self.set_archived(sid_exact, False) is not None
            elif canonical == "pin":
                ok = self.set_pinned(sid_exact, True) is not None
            elif canonical == "unpin":
                ok = self.set_pinned(sid_exact, False) is not None
            elif canonical == "delete":
                ok = self.delete_session(sid_exact)
                if ok:
                    deleted_ids.append(sid_exact)
                else:
                    missing.append(sid)
                continue
            elif canonical == "folder":
                ok = self.set_folder(sid_exact, str(folder or "")) is not None
            elif canonical == "tag":
                ok = self.add_tags(sid_exact, tags_arg) is not None
            else:  # untag
                ok = self.remove_tags(sid_exact, tags_arg) is not None
            if ok:
                updated.append(sid_exact)
            else:
                missing.append(sid)
        affected = [*updated, *deleted_ids]
        payload: dict[str, Any] = {
            "ok": True,
            "action": canonical,
            "updated": len(updated),
            "deleted": len(deleted_ids),
            "count": len(affected),
            "session_ids": affected,
            "ids": affected,
            "updated_ids": updated,
            "deleted_ids": deleted_ids,
            "missing": missing,
        }
        if canonical == "folder":
            payload["folder"] = self._clean_folder_name(folder)
        if canonical in ("tag", "untag"):
            payload["tags"] = list(self._clean_tags(tags_arg))
        return payload

    def session_stats(self, session_ids: Any = None
                      ) -> dict[str, dict[str, Any]]:
        """Cheap read-only per-session stats (turn_count/model/badges)."""
        if self._missing:
            return {}
        requested: list[str] | None = None
        if session_ids is not None:
            if isinstance(session_ids, str):
                session_ids = [session_ids]
            requested = [str(v or "").strip() for v in session_ids
                         if str(v or "").strip()]
            if not requested:
                return {}
        with self._lock:
            conn = self._conn
            cols = self._session_columns
            select_cols = ["session_id", "metadata_json"]
            if "worktree_status" in cols:
                select_cols.append("worktree_status")
            if "status_badge" in cols:
                select_cols.append("status_badge")
            if requested is None:
                rows = conn.execute(
                    f"SELECT {', '.join(select_cols)} FROM sessions").fetchall()
            else:
                chunks = [requested[i:i + 400]
                          for i in range(0, len(requested), 400)]
                rows = []
                for chunk in chunks:
                    marks = ",".join("?" for _ in chunk)
                    rows.extend(conn.execute(
                        f"SELECT {', '.join(select_cols)} FROM sessions"
                        f" WHERE session_id IN ({marks})", chunk).fetchall())
            out: dict[str, dict[str, Any]] = {}
            for row in rows:
                sid = str(row["session_id"])
                meta = self._loads(row["metadata_json"])
                out[sid] = {
                    "turn_count": 0,
                    "model": str(meta.get("model") or ""),
                    "worktree_status": (str(row["worktree_status"] or "")
                                        if "worktree_status" in cols else ""),
                    "status_badge": (str(row["status_badge"] or "")
                                     if "status_badge" in cols else ""),
                }
            if not out:
                return out
            # turn counts (one grouped query per chunk / all)
            try:
                if requested is None:
                    count_rows = conn.execute(
                        "SELECT session_id, COUNT(*) AS n FROM turns"
                        " GROUP BY session_id").fetchall()
                else:
                    count_rows = []
                    ids = list(out.keys())
                    for chunk in [ids[i:i + 400]
                                  for i in range(0, len(ids), 400)]:
                        marks = ",".join("?" for _ in chunk)
                        count_rows.extend(conn.execute(
                            "SELECT session_id, COUNT(*) AS n FROM turns"
                            f" WHERE session_id IN ({marks})"
                            " GROUP BY session_id", chunk).fetchall())
                for row in count_rows:
                    sid = str(row["session_id"])
                    if sid in out:
                        out[sid]["turn_count"] = int(row["n"] or 0)
            except sqlite3.Error:
                pass
            # latest nonempty turn model (ordered ascending; last write wins)
            try:
                if requested is None:
                    model_rows = conn.execute(
                        "SELECT session_id, model FROM turns"
                        " WHERE model <> ''"
                        " ORDER BY created_at ASC, rowid ASC").fetchall()
                else:
                    model_rows = []
                    ids = list(out.keys())
                    for chunk in [ids[i:i + 400]
                                  for i in range(0, len(ids), 400)]:
                        marks = ",".join("?" for _ in chunk)
                        model_rows.extend(conn.execute(
                            "SELECT session_id, model FROM turns"
                            " WHERE model <> ''"
                            f" AND session_id IN ({marks})"
                            " ORDER BY created_at ASC, rowid ASC",
                            chunk).fetchall())
                for row in model_rows:
                    sid = str(row["session_id"])
                    if sid in out and str(row["model"] or "").strip():
                        out[sid]["model"] = str(row["model"]).strip()
            except sqlite3.Error:
                pass
        return out

    # -- metadata mutations ------------------------------------------------
    def rename_session(self, session_id: str, title: str) -> SessionRecord | None:
        sid = str(session_id or "").strip()
        if not sid:
            return None
        title = self._redact(str(title or "").strip())
        with self.write_transaction():
            cur = self._conn.execute(
                "UPDATE sessions SET title = ?, updated_at = ?"
                " WHERE session_id = ?", (title, _now(), sid))
            if not cur.rowcount:
                return None
        return self.get_session(sid)

    def set_pinned(self, session_id: str, pinned: bool) -> SessionRecord | None:
        sid = str(session_id or "").strip()
        if not sid:
            return None
        with self.write_transaction():
            cur = self._conn.execute(
                "UPDATE sessions SET pinned = ?, updated_at = ?"
                " WHERE session_id = ?", (1 if pinned else 0, _now(), sid))
            if not cur.rowcount:
                return None
        return self.get_session(sid)

    def set_archived(self, session_id: str, archived: bool) -> SessionRecord | None:
        sid = str(session_id or "").strip()
        if not sid:
            return None
        with self.write_transaction():
            cur = self._conn.execute(
                "UPDATE sessions SET archived = ?, updated_at = ?"
                " WHERE session_id = ?", (1 if archived else 0, _now(), sid))
            if not cur.rowcount:
                return None
        return self.get_session(sid)

    def update_git_meta(self, session_id: str, *, git_branch: str | None = None,
                         pr_url: str | None = None) -> SessionRecord | None:
        sid = str(session_id or "").strip()
        if not sid:
            return None
        sets: list[str] = []
        params: list[Any] = []
        if git_branch is not None:
            sets.append("git_branch = ?")
            params.append(str(git_branch or "").strip())
        if pr_url is not None:
            sets.append("pr_url = ?")
            params.append(self._redact(str(pr_url or "").strip()))
        if not sets:
            return self.get_session(sid)
        sets.append("updated_at = ?")
        params.append(_now())
        params.append(sid)
        with self.write_transaction():
            cur = self._conn.execute(
                f"UPDATE sessions SET {', '.join(sets)} WHERE session_id = ?",
                params)
            if not cur.rowcount:
                return None
        return self.get_session(sid)

    def update_session_metadata(
        self, session_id: str, patch: dict[str, Any]
    ) -> bool:
        """Atomically merge ``patch`` into ``sessions.metadata_json`` without
        touching turns or titles."""
        sid = str(session_id or "").strip()
        if not sid or self._missing or not isinstance(patch, dict) or not patch:
            return False
        with self.write_transaction():
            row = self._conn.execute(
                "SELECT metadata_json FROM sessions WHERE session_id = ?",
                (sid,),
            ).fetchone()
            if row is None:
                return False
            merged = self._loads(row["metadata_json"])
            merged.update(patch)
            cur = self._conn.execute(
                "UPDATE sessions SET metadata_json = ? WHERE session_id = ?",
                (self._redact_json(merged), sid),
            )
            return bool(cur.rowcount)

    # -- WP-9621 durable cutover routing reference -------------------------
    def save_cutover_ref(self, session_id: str, ref: dict[str, Any]) -> bool:
        """Persist the authoritative ledger/policy reference for a session.

        The canonical routing state lives in the billing ledger; the session
        stores only the validated ledger reference and policy/root identity
        (never credentials).  A fresh session has no reference and therefore
        never inherits another session's chain.
        """
        sid = str(session_id or "").strip()
        if not sid or not isinstance(ref, dict):
            return False
        safe = {
            "schema": "wp9621.session-ref.v1",
            "ledger_path": str(ref.get("ledger_path") or ""),
            "root_task_id": str(ref.get("root_task_id") or ""),
            "session_id": str(ref.get("session_id") or sid),
            "policy_revision": int(ref.get("policy_revision") or 0),
            "source_revision": int(ref.get("source_revision") or 0),
        }
        # The validated ledger path is local state intended to be re-read
        # (SEC-4: private-path redaction applies to user-facing surfaces, not
        # this internal reference); other fields still go through redaction.
        with self.write_transaction():
            row = self._conn.execute(
                "SELECT metadata_json FROM sessions WHERE session_id = ?",
                (sid,)).fetchone()
            if row is None:
                return False
            merged = self._loads(row["metadata_json"])
            others = self._redact_data(
                {k: v for k, v in merged.items() if k != "cutover_ref"})
            clean_ref = self._redact_data(
                {k: v for k, v in safe.items() if k != "ledger_path"})
            clean_ref["ledger_path"] = safe["ledger_path"]
            merged = {**others, "cutover_ref": clean_ref}
            cur = self._conn.execute(
                "UPDATE sessions SET metadata_json = ? WHERE session_id = ?",
                (self._dumps(merged), sid),
            )
            return bool(cur.rowcount)

    def load_cutover_ref(self, session_id: str) -> dict[str, Any] | None:
        sid = str(session_id or "").strip()
        if not sid or self._missing:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT metadata_json FROM sessions WHERE session_id = ?",
                (sid,)).fetchone()
        if row is None:
            return None
        try:
            meta = self._loads(row["metadata_json"])
        except Exception:
            return None
        ref = meta.get("cutover_ref") if isinstance(meta, dict) else None
        return dict(ref) if isinstance(ref, dict) else None

    # -- root-task continuity (WP-9314) -----------------------------------
    def _read_root_task_row(self, session_id: str) -> dict[str, Any] | None:
        sid = str(session_id or "").strip()
        if not sid or self._missing:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT metadata_json FROM sessions WHERE session_id = ?",
                (sid,)).fetchone()
        if row is None:
            return None
        metadata = self._loads(row["metadata_json"])
        raw = metadata.get("root_task")
        if isinstance(raw, dict):
            return raw
        return None

    def save_root_task(self, session_id: str,
                       root_task: Any) -> RootTaskRecord:
        """Persist the durable root-task record on one session atomically.

        Stored inside ``sessions.metadata_json['root_task']`` so older stores
        and older session records remain fully readable without a destructive
        schema rewrite.
        """
        sid = str(session_id or "").strip()
        if not sid or self._missing:
            raise ValueError(f"no such session: {session_id!r}")
        record = RootTaskRecord.from_dict(root_task)
        record.touch()
        payload = self._redact_json(record.to_dict())
        with self.write_transaction():
            row = self._conn.execute(
                "SELECT metadata_json FROM sessions WHERE session_id = ?",
                (sid,)).fetchone()
            if row is None:
                raise ValueError(f"no such session: {session_id!r}")
            metadata = self._loads(row["metadata_json"])
            metadata["root_task"] = json.loads(payload)
            cur = self._conn.execute(
                "UPDATE sessions SET metadata_json = ?, updated_at = ?"
                " WHERE session_id = ?",
                (self._redact_json(metadata), _now(), sid))
            if not cur.rowcount:
                raise ValueError(f"no such session: {session_id!r}")
        return self.get_root_task(sid) or record  # type: ignore[return-value]

    def update_root_task(self, session_id: str, root_task: Any
                         ) -> RootTaskRecord:
        """Merge a root-task snapshot/event into the persisted record."""
        existing = self.get_root_task(session_id)
        if existing is None:
            return self.save_root_task(session_id, root_task)
        existing.merge(root_task)
        existing.touch()
        return self.save_root_task(session_id, existing)

    def record_root_task_event(self, session_id: str, event: dict[str, Any]
                               ) -> tuple[RootTaskRecord, bool]:
        """Apply one root-task event idempotently and persist it."""
        existing = self.get_root_task(session_id) or RootTaskRecord()
        changed = existing.apply_event(event)
        if changed:
            self.save_root_task(session_id, existing)
        return existing, changed

    def get_root_task(self, session_id: str) -> RootTaskRecord | None:
        raw = self._read_root_task_row(session_id)
        if raw is None:
            return None
        return RootTaskRecord.from_dict(raw)

    def load_root_task(self, session_id: str) -> dict[str, Any]:
        record = self.get_root_task(session_id)
        return record.to_dict() if record is not None else {}

    def clear_root_task(self, session_id: str) -> bool:
        sid = str(session_id or "").strip()
        if not sid or self._missing:
            return False
        with self.write_transaction():
            row = self._conn.execute(
                "SELECT metadata_json FROM sessions WHERE session_id = ?",
                (sid,)).fetchone()
            if row is None:
                return False
            metadata = self._loads(row["metadata_json"])
            if "root_task" not in metadata:
                return False
            metadata.pop("root_task", None)
            cur = self._conn.execute(
                "UPDATE sessions SET metadata_json = ?, updated_at = ?"
                " WHERE session_id = ?",
                (self._redact_json(metadata), _now(), sid))
            return bool(cur.rowcount)

    # -- full-text search --------------------------------------------------
    def search(self, query: str, *, limit: int = 20,
               include_archived: bool = False, git_branch: str = "",
               pr_url: str = "", folder: str | None = None,
               tag: str = "", model: str = "") -> list[SearchHit]:
        """FTS5 search over turn content plus session title/folder/tag/branch/
        model matching.

        Returns `SearchHit` records with a bounded (<= 200 char) redacted
        snippet. When FTS5 is unavailable the same query degrades to a
        parameterized `LIKE` scan (rank 0.0)."""
        q = str(query or "").strip()
        if not q or self._missing:
            return []
        limit = max(1, int(limit or 20))
        branch = str(git_branch or "").strip()
        pr = str(pr_url or "").strip()
        tag_filter = self._clean_tag(tag).casefold() if str(tag or "").strip() else ""
        model_filter = str(model or "").strip().casefold()
        with self._lock:
            allowed = self._search_scope_ids_locked(
                include_archived, branch, pr, folder, tag_filter, model_filter)
            if allowed is not None and not allowed:
                return []
            if self._fts5_enabled:
                hits = self._search_fts5(
                    q, limit, include_archived, branch, pr, folder=folder,
                    allowed_ids=allowed)
            else:
                hits = self._search_like(
                    q, limit, include_archived, branch, pr, folder=folder,
                    allowed_ids=allowed)
            if hits:
                ids = list({h.session_id for h in hits})
                turn_models = self._latest_turn_models_locked(ids)
                updated_hits = []
                for h in hits:
                    model_val = turn_models.get(h.session_id) or (
                        str(h.metadata.get("model") or "")
                        if isinstance(h.metadata, dict) else "")
                    if model_val and model_val != h.model:
                        updated_hits.append(replace(h, model=model_val))
                    else:
                        updated_hits.append(h)
                hits = updated_hits
        return hits

    @staticmethod
    def _fts5_match(query: str) -> str:
        """Quote every whitespace token so ``-``, ``:``, ``*``, quotes and
        operators in user input can never raise `OperationalError`."""
        parts = ['"' + tok.replace('"', '""') + '"' for tok in query.split()]
        return " ".join(parts)

    @staticmethod
    def _bounded_snippet(text: str, limit: int = 200) -> str:
        text = " ".join(str(text or "").split())
        if len(text) <= limit:
            return text
        return text[:limit].rstrip() + "…"

    def _session_filters(self, include_archived: bool, branch: str, pr: str,
                         folder: str | None = None,
                         allowed_ids: set[str] | list[str] | None = None
                         ) -> tuple[str, list[Any]]:
        """Shared WHERE fragment + params for search queries (sessions alias)."""
        where: list[str] = []
        params: list[Any] = []
        if not include_archived:
            where.append("s.archived = 0")
        if branch:
            where.append("s.git_branch = ?")
            params.append(branch)
        if pr:
            where.append("s.pr_url = ?")
            params.append(pr)
        if folder is not None:
            wanted_folder = self._clean_folder_name(folder)
            if self._has_session_column("folder_name"):
                where.append("s.folder_name = ?")
                params.append(wanted_folder)
            elif wanted_folder:
                where.append("0 = 1")
        if allowed_ids is not None:
            ids = sorted({str(v) for v in allowed_ids if str(v)})
            if not ids:
                where.append("0 = 1")
            else:
                or_parts: list[str] = []
                for i in range(0, len(ids), 400):
                    chunk = ids[i:i + 400]
                    marks = ",".join("?" for _ in chunk)
                    or_parts.append(f"s.session_id IN ({marks})")
                    params.extend(chunk)
                where.append("(" + " OR ".join(or_parts) + ")")
        clause = (" AND " + " AND ".join(where)) if where else ""
        return clause, params

    def _latest_turn_models_locked(self, session_ids: list[str]
                                   ) -> dict[str, str]:
        if not session_ids or self._conn is None:
            return {}
        models: dict[str, str] = {}
        for i in range(0, len(session_ids), 400):
            chunk = session_ids[i:i + 400]
            marks = ",".join("?" for _ in chunk)
            try:
                rows = self._conn.execute(
                    "SELECT session_id, model FROM turns"
                    f" WHERE model <> '' AND session_id IN ({marks})"
                    " ORDER BY created_at ASC, rowid ASC", chunk).fetchall()
            except sqlite3.Error:
                return models
            for row in rows:
                model = str(row["model"] or "").strip()
                if model:
                    models[str(row["session_id"])] = model
        return models

    def _search_scope_ids_locked(self, include_archived: bool, branch: str,
                                 pr: str, folder: str | None,
                                 tag_filter: str, model_filter: str
                                 ) -> set[str] | None:
        """Resolve tag/model filters to a bounded session-id allow-list."""
        if not tag_filter and not model_filter:
            return None
        cols = self._session_columns
        select_cols = ["session_id", "metadata_json"]
        if "tags_json" in cols:
            select_cols.append("tags_json")
        where: list[str] = []
        params: list[Any] = []
        if not include_archived:
            where.append("archived = 0")
        if branch:
            where.append("git_branch = ?")
            params.append(branch)
        if pr:
            where.append("pr_url = ?")
            params.append(pr)
        if folder is not None:
            wanted_folder = self._clean_folder_name(folder)
            if "folder_name" in cols:
                where.append("folder_name = ?")
                params.append(wanted_folder)
            elif wanted_folder:
                return set()
        sql = f"SELECT {', '.join(select_cols)} FROM sessions"
        if where:
            sql += " WHERE " + " AND ".join(where)
        try:
            rows = self._conn.execute(sql, params).fetchall()
        except sqlite3.Error:
            return set()
        candidates: list[tuple[str, str, tuple[str, ...]]] = []
        for row in rows:
            sid = str(row["session_id"])
            tags = (self._parse_tags(row["tags_json"])
                    if "tags_json" in cols else ())
            if tag_filter and tag_filter not in {
                    t.casefold() for t in tags}:
                continue
            meta_model = ""
            try:
                meta = self._loads(row["metadata_json"])
                meta_model = str(meta.get("model") or "").strip()
            except Exception:
                meta_model = ""
            candidates.append((sid, meta_model, tags))
        if not model_filter:
            return {sid for sid, _m, _t in candidates}
        turn_models = self._latest_turn_models_locked(
            [sid for sid, _m, _t in candidates])
        return {
            sid for sid, meta_model, _t in candidates
            if self._model_matches(
                turn_models.get(sid) or meta_model, model_filter)
        }

    def _hit_from_session_row(self, r: sqlite3.Row, *, turn_id: str = "",
                              role: str = "title", snippet: str = "",
                              rank: float = 0.0) -> SearchHit:
        keys = set(r.keys())
        tags = (self._parse_tags(r["tags_json"])
                if "tags_json" in keys else ())
        metadata = self._loads(
            r["metadata_json"] if "metadata_json" in keys else "{}")
        return SearchHit(
            session_id=str(r["session_id"]),
            title=str(r["title"]),
            project_root=str(r["project_root"]),
            mode=str(r["mode"]),
            git_branch=str(r["git_branch"]),
            pr_url=str(r["pr_url"]),
            pinned=bool(r["pinned"]),
            archived=bool(r["archived"]),
            updated_at=float(r["updated_at"]),
            turn_id=turn_id,
            role=role,
            snippet=snippet,
            rank=rank,
            metadata=metadata,
            folder_name=(str(r["folder_name"] or "")
                         if "folder_name" in keys else ""),
            tags=tags,
            model=str(metadata.get("model") or ""),
            parent_session_id=(str(r["parent_session_id"] or "")
                               if "parent_session_id" in keys else ""),
            worktree_path=(str(r["worktree_path"] or "")
                           if "worktree_path" in keys else ""),
            worktree_status=(str(r["worktree_status"] or "")
                             if "worktree_status" in keys else ""),
            status_badge=(str(r["status_badge"] or "")
                          if "status_badge" in keys else ""),
        )

    def _search_fts5(self, q: str, limit: int, include_archived: bool,
                     branch: str, pr: str, folder: str | None = None,
                     allowed_ids: set[str] | list[str] | None = None
                     ) -> list[SearchHit]:
        clause, params = self._session_filters(
            include_archived, branch, pr, folder=folder,
            allowed_ids=allowed_ids)
        match = self._fts5_match(q)
        sql = (
            "SELECT t.turn_id, t.role AS turn_role, s.*,"
            " bm25(turns_fts) AS rank,"
            " snippet(turns_fts, 3, '', '', '…', 24) AS snip"
            " FROM turns_fts"
            " JOIN turns t ON t.turn_id = turns_fts.turn_id"
            " JOIN sessions s ON s.session_id = t.session_id"
            f" WHERE turns_fts MATCH ?{clause}"
            " ORDER BY rank ASC LIMIT ?")
        rows = self._conn.execute(sql, [match, *params, limit]).fetchall()
        hits = [
            self._hit_from_session_row(
                r,
                turn_id=str(r["turn_id"]),
                role=str(r["turn_role"]),
                snippet=self._redact(self._bounded_snippet(r["snip"])),
                rank=float(r["rank"] or 0.0),
            )
            for r in rows
        ]
        hits.extend(self._search_titles(
            q, limit, include_archived, branch, pr, folder=folder,
            allowed_ids=allowed_ids, seen={h.session_id for h in hits}))
        return hits

    def _search_titles(self, q: str, limit: int, include_archived: bool,
                       branch: str, pr: str,
                       seen: set[str] | None = None,
                       folder: str | None = None,
                       allowed_ids: set[str] | list[str] | None = None
                       ) -> list[SearchHit]:
        seen = seen or set()
        clause, params = self._session_filters(
            include_archived, branch, pr, folder=folder,
            allowed_ids=allowed_ids)
        needle = "%" + q.replace("\\", "\\\\").replace("%", "\\%") \
                     .replace("_", "\\_") + "%"
        cols = self._session_columns
        like_parts = ["s.title LIKE ? ESCAPE '\\'"]
        if "folder_name" in cols:
            like_parts.append("s.folder_name LIKE ? ESCAPE '\\'")
        if "tags_json" in cols:
            like_parts.append("s.tags_json LIKE ? ESCAPE '\\'")
        like_parts.extend([
            "s.git_branch LIKE ? ESCAPE '\\'",
            "s.pr_url LIKE ? ESCAPE '\\'",
            "s.metadata_json LIKE ? ESCAPE '\\'",
            "EXISTS (SELECT 1 FROM turns mt WHERE mt.session_id = s.session_id"
            " AND mt.model LIKE ? ESCAPE '\\')",
        ])
        match_clause = "(" + " OR ".join(like_parts) + ")"
        sql = (f"SELECT s.* FROM sessions s WHERE {match_clause}{clause}"
               " ORDER BY s.pinned DESC, s.updated_at DESC, s.rowid DESC"
               " LIMIT ?")
        rows = self._conn.execute(
            sql, [needle] * len(like_parts) + [*params, limit]).fetchall()
        hits: list[SearchHit] = []
        for r in rows:
            sid = str(r["session_id"])
            if sid in seen:
                continue
            keys = set(r.keys())
            snippet_source = str(r["title"] or "")
            q_low = q.casefold()
            candidates = [snippet_source]
            if "folder_name" in keys:
                candidates.append(str(r["folder_name"] or ""))
            if "tags_json" in keys:
                candidates.append(" ".join(self._parse_tags(r["tags_json"])))
            candidates.extend([
                str(r["git_branch"] or ""),
                str(r["metadata_json"] or ""),
            ])
            for cand in candidates:
                if cand and q_low in cand.casefold():
                    snippet_source = cand
                    break
            hits.append(self._hit_from_session_row(
                r,
                turn_id="",
                role="title",
                snippet=self._redact(self._bounded_snippet(snippet_source)),
                rank=0.0,
            ))
        return hits

    def _search_like(self, q: str, limit: int, include_archived: bool,
                     branch: str, pr: str, folder: str | None = None,
                     allowed_ids: set[str] | list[str] | None = None
                     ) -> list[SearchHit]:
        clause, params = self._session_filters(
            include_archived, branch, pr, folder=folder,
            allowed_ids=allowed_ids)
        needle = "%" + q.replace("\\", "\\\\").replace("%", "\\%") \
                     .replace("_", "\\_") + "%"
        sql = ("SELECT t.turn_id, t.role AS turn_role, t.content, s.*"
               " FROM turns t JOIN sessions s ON s.session_id = t.session_id"
               f" WHERE t.content LIKE ? ESCAPE '\\'{clause}"
               " ORDER BY s.pinned DESC, s.updated_at DESC, t.rowid DESC"
               " LIMIT ?")
        rows = self._conn.execute(sql, [needle, *params, limit]).fetchall()
        hits = [
            self._hit_from_session_row(
                r,
                turn_id=str(r["turn_id"]),
                role=str(r["turn_role"]),
                snippet=self._redact(self._bounded_snippet(
                    self._make_snippet(str(r["content"]), q))),
                rank=0.0,
            )
            for r in rows
        ]
        hits.extend(self._search_titles(
            q, limit, include_archived, branch, pr, folder=folder,
            allowed_ids=allowed_ids, seen={h.session_id for h in hits}))
        return hits

    @staticmethod
    def _make_snippet(content: str, needle: str, limit: int = 200) -> str:
        """A plain-text window of `content` around the first `needle` match."""
        text = str(content or "")
        low = text.lower()
        idx = low.find(needle.lower())
        if idx < 0:
            return " ".join(text.split())[:limit]
        start = max(0, idx - limit // 2)
        end = min(len(text), idx + len(needle) + limit // 2)
        window = text[start:end]
        prefix = "…" if start > 0 else ""
        suffix = "…" if end < len(text) else ""
        return prefix + " ".join(window.split()) + suffix

    def _get_branch(self, session_id: str, branch_name: str) -> BranchRecord | None:
        if self._missing:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM branches WHERE session_id = ? AND branch_name = ?",
                (session_id, branch_name)).fetchone()
            return self._branch_from_row(row)

    def list_branches(self, session_id: str) -> list[BranchRecord]:
        sid = str(session_id or "")
        if self._missing:
            return []
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM branches WHERE session_id = ?"
                " ORDER BY created_at ASC, rowid ASC", (sid,)).fetchall()
        return [b for b in (self._branch_from_row(r) for r in rows) if b is not None]

    # -- turn recording ----------------------------------------------------
    def append_turn(self, session_id: str, role: str, content: str, *,
                    branch_name: str | None = None, parent_turn_id: str | None = None,
                    model: str = "", profile: str = "", checkpoint_id: str = "",
                    tokens_in: int = 0, tokens_out: int = 0, cost_usd: float = 0.0,
                    stop_reason: str = "",
                    metadata: dict | None = None) -> TurnNode:
        role = str(role or "user").strip().lower()
        if role not in _TURN_ROLES:
            role = "user"
        sid = str(session_id or "")
        content = str(content or "")
        # WP-9004: the whole read-modify-write (session/branch reads, seq
        # computation, turn insert, head updates AND the final read-back)
        # is ONE BEGIN IMMEDIATE transaction under the lock: two
        # concurrent appends can never compute the same seq or observe a
        # half-updated head, and the read-back cannot race another writer.
        with self.write_transaction():
            return self._append_turn_tx(
                sid, role, content, branch_name=branch_name,
                parent_turn_id=parent_turn_id, model=model, profile=profile,
                checkpoint_id=checkpoint_id, tokens_in=tokens_in,
                tokens_out=tokens_out, cost_usd=cost_usd,
                stop_reason=stop_reason, metadata=metadata)

    def _append_turn_tx(self, sid: str, role: str, content: str, *,
                        branch_name: str | None = None,
                        parent_turn_id: str | None = None,
                        model: str = "", profile: str = "",
                        checkpoint_id: str = "", tokens_in: int = 0,
                        tokens_out: int = 0, cost_usd: float = 0.0,
                        stop_reason: str = "",
                        metadata: dict | None = None) -> TurnNode:
        """Append one turn and advance both heads (caller holds a
        ``write_transaction``)."""
        sess_row = self._conn.execute(
            "SELECT * FROM sessions WHERE session_id = ?", (sid,)).fetchone()
        if sess_row is None:
            raise ValueError(f"no such session: {sid!r}")
        branch = str(branch_name or "") or str(sess_row["active_branch"]) or _DEFAULT_BRANCH
        # Ensure the branch row exists (fork may have been recorded out of
        # band, or the session was created without one).
        b_row = self._conn.execute(
            "SELECT * FROM branches WHERE session_id = ? AND branch_name = ?",
            (sid, branch)).fetchone()
        now = _now()
        parent = str(parent_turn_id or "") or None
        if parent is None:
            parent = (str(b_row["head_turn_id"]) if b_row is not None
                      and b_row["head_turn_id"] else str(sess_row["head_turn_id"]) or None)
        seq_row = self._conn.execute(
            "SELECT COALESCE(MAX(seq), 0) AS m FROM turns"
            " WHERE session_id = ? AND branch_name = ?", (sid, branch)).fetchone()
        seq = int(seq_row["m"]) + 1
        tid = new_turn_id()
        redacted = self._redact(content)
        model_s = str(model or "").strip()
        profile_s = str(profile or "").strip()
        # WP-9704: never persist a turn with blank model/profile when the
        # effective run config (or session metadata) is available.
        if not model_s or not profile_s:
            try:
                from . import session_ctx as _sctx
                _sess = _sctx.current_session()
                _cfg = getattr(_sess, "cfg", None) if _sess is not None else None
                if _cfg is not None:
                    if not model_s:
                        model_s = str(getattr(_cfg, "model", "") or "")
                    if not profile_s:
                        profile_s = str(getattr(_cfg, "active_profile", "") or "")
            except Exception:
                pass
        if not model_s or not profile_s:
            try:
                _meta = self._loads(sess_row["metadata_json"])
                if not model_s:
                    model_s = str(_meta.get("model") or "")
                if not profile_s:
                    profile_s = str(_meta.get("profile") or "")
            except Exception:
                pass
        # WP-9902: if a caller attached usage stats in metadata but did not
        # pass explicit columns, populate the durable turn metrics from them.
        stop_s = str(stop_reason or "").strip()[:160]
        meta_for_write = metadata
        meta_obj = dict(metadata) if isinstance(metadata, dict) else {}
        if not stop_s:
            stop_s = str(meta_obj.get("stop_reason") or "").strip()[:160]
        if role == "assistant" and not (tokens_in or tokens_out or cost_usd):
            try:
                _candidates = []
                for _cand in (meta_obj.get("stats"), meta_obj.get("usage"),
                              meta_obj):
                    if isinstance(_cand, dict):
                        _candidates.append(_cand)
                for _st in _candidates:
                    if not tokens_in:
                        tokens_in = int(
                            _st.get("tokens_in")
                            or _st.get("prompt_tokens") or 0)
                    if not tokens_out:
                        tokens_out = int(
                            _st.get("tokens_out")
                            or _st.get("completion_tokens") or 0)
                    if not cost_usd:
                        cost_usd = float(
                            _st.get("cost_usd")
                            or _st.get("cost") or 0.0)
                    if tokens_in or tokens_out or cost_usd:
                        break
            except (TypeError, ValueError, AttributeError):
                pass
        if stop_s:
            meta_obj["stop_reason"] = stop_s
            meta_for_write = meta_obj
        self._conn.execute(
            "INSERT INTO turns"
            "(turn_id, session_id, branch_name, parent_turn_id, seq,"
            " role, content, model, profile, checkpoint_id, tokens_in,"
            " tokens_out, cost_usd, stop_reason, created_at, metadata_json)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (tid, sid, branch, parent, seq, role, redacted,
             model_s, profile_s, str(checkpoint_id or ""),
             int(tokens_in or 0), int(tokens_out or 0), float(cost_usd or 0.0),
             stop_s, now, self._redact_json(meta_for_write)))
        self._conn.execute(
            "INSERT INTO branches(session_id, branch_name, head_turn_id,"
            " parent_branch, fork_turn_id, summary, worktree_path,"
            " worktree_branch, created_at)"
            " VALUES (?, ?, ?, NULL, NULL, '', '', '', ?)"
            " ON CONFLICT(session_id, branch_name) DO UPDATE SET"
            " head_turn_id = excluded.head_turn_id",
            (sid, branch, tid, now))
        current_title = str(sess_row["title"] or "").strip()
        if role == "user" and not current_title and str(redacted).strip():
            new_title = derive_session_title(redacted, fallback="Session",
                                             max_len=48)
            self._conn.execute(
                "UPDATE sessions SET title = ?, head_turn_id = ?,"
                " active_branch = ?, updated_at = ? WHERE session_id = ?",
                (new_title, tid, branch, now, sid))
        else:
            self._conn.execute(
                "UPDATE sessions SET head_turn_id = ?, active_branch = ?,"
                " updated_at = ? WHERE session_id = ?",
                (tid, branch, now, sid))
        row = self._conn.execute(
            "SELECT * FROM turns WHERE turn_id = ?", (tid,)).fetchone()
        return self._turn_from_row(row)  # type: ignore[return-value]

    def set_turn_checkpoint(self, turn_id: str, checkpoint_id: str) -> bool:
        """Link an already-written turn to a checkpoint (BUG-5107).

        The CLI persists the user turn at run start, before the task creates
        its baseline checkpoint; this attaches that baseline once it exists so
        `/rewind` restores the files that turn's task started from."""
        tid = str(turn_id or "").strip()
        cid = str(checkpoint_id or "").strip()
        if not tid or not cid:
            return False
        with self.write_transaction():
            cur = self._conn.execute(
                "UPDATE turns SET checkpoint_id = ? WHERE turn_id = ?",
                (cid, tid))
            return bool(cur.rowcount)

    def get_turn(self, turn_id: str) -> TurnNode | None:
        tid = str(turn_id or "").strip()
        if not tid or self._missing:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM turns WHERE turn_id = ?", (tid,)).fetchone()
            if row is None:
                rows = self._conn.execute(
                    "SELECT * FROM turns WHERE turn_id LIKE ?",
                    (tid + "%",)).fetchall()
                if len(rows) == 1:
                    row = rows[0]
            return self._turn_from_row(row)

    def lineage(self, session_id: str, *, turn_id: str | None = None,
                branch_name: str | None = None) -> list[TurnNode]:
        """Reconstruct the linear path root -> head (or root -> `turn_id`).

        Follows `parent_turn_id` links from the head back to the root and
        returns the turns in chronological order. One query loads every turn
        for the session (no N+1 ``get_turn`` per hop); the chain is then walked
        in memory.
        """
        sid = str(session_id or "")
        if not sid or self._missing:
            return []
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM turns WHERE session_id = ?", (sid,)).fetchall()
            by_id: dict[str, TurnNode] = {}
            for r in rows:
                t = self._turn_from_row(r)
                if t is not None:
                    by_id[t.turn_id] = t
            if not by_id:
                return []
            if turn_id:
                node = by_id.get(turn_id)
                if node is None:
                    # Allow a unique prefix, like `get_turn()`.
                    matches = [t for tid, t in by_id.items()
                               if tid.startswith(turn_id)]
                    node = matches[0] if len(matches) == 1 else None
            else:
                if branch_name:
                    b = self._get_branch(sid, branch_name)
                    head = b.head_turn_id if b else None
                else:
                    sess = self.get_session(sid)
                    head = sess.head_turn_id if sess else None
                node = by_id.get(head) if head else None
            if node is None:
                return []
            chain: list[TurnNode] = []
            seen: set[str] = set()
            cur: TurnNode | None = node
            while cur is not None and cur.turn_id not in seen:
                seen.add(cur.turn_id)
                chain.append(cur)
                cur = by_id.get(cur.parent_turn_id) if cur.parent_turn_id else None
            chain.reverse()
            return chain

    # -- tree rendering ----------------------------------------------------
    def render_tree(self, session_id: str, *, ascii_only: bool = False) -> str:
        sid = str(session_id or "")
        sess = self.get_session(sid)
        if sess is None:
            return f"(no session {sid!r})"
        branches = self.list_branches(sid)
        turns = self._all_turns(sid)
        turn_by_id = {t.turn_id: t for t in turns}

        branch_mark = "*" if ascii_only else "\u25cf"
        turn_mark = "-" if ascii_only else "\u2022"

        lines: list[str] = [
            f"session {sid} [{sess.mode}] {sess.title or '(untitled)'}",
            f"  project_root: {sess.project_root or '(global)'}",
        ]
        total_archives = self.count_compaction_archives(sid)
        if total_archives > 0:
            lines.append(f"  compaction_archives: {total_archives}")
        for b in branches:
            active = b.branch_name == sess.active_branch
            marker = f"{branch_mark} " if active else "  "
            parent = f" (forked from {b.fork_turn_id})" if b.fork_turn_id else ""
            b_archives = (self.count_compaction_archives(sid, b.branch_name)
                          if total_archives > 0 else 0)
            archived_tag = (
                f" [{b_archives} archived compaction{'s' if b_archives != 1 else ''}]"
                if b_archives > 0 else ""
            )
            summary = f" -- {b.summary}" if b.summary else ""
            lines.append(
                f"  {marker}{b.branch_name}{' (active)' if active else ''}"
                f"{parent}{archived_tag}{summary}")
            head = b.head_turn_id
            chain: list[TurnNode] = []
            seen: set[str] = set()
            cur = turn_by_id.get(head) if head else None
            while cur is not None and cur.turn_id not in seen:
                seen.add(cur.turn_id)
                chain.append(cur)
                cur = turn_by_id.get(cur.parent_turn_id) if cur.parent_turn_id else None
            chain.reverse()
            for t in chain:
                preview = " ".join(t.content.split())[:60]
                cp = f" [{t.checkpoint_id}]" if t.checkpoint_id else ""
                lines.append(f"      {turn_mark} {t.turn_id} {t.role}"
                             f"{cp}: {preview}")
        return "\n".join(lines)

    def list_turns(self, session_id: str) -> list[TurnNode]:
        """Every recorded turn for a session in execution order (oldest
        first), including turns on inactive branches."""
        return self._all_turns(str(session_id or ""))

    def _all_turns(self, session_id: str) -> list[TurnNode]:
        if self._missing:
            return []
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM turns WHERE session_id = ? ORDER BY seq ASC",
                (session_id,)).fetchall()
        return [t for t in (self._turn_from_row(r) for r in rows) if t is not None]

    # -- branching ---------------------------------------------------------
    def fork_branch(self, session_id: str, new_branch: str, *,
                    from_turn_id: str | None = None, summary: str = "",
                    create_worktree: bool = False,
                    checkpoint_id: str = "",
                    from_checkpoint_id: str = "",
                    model: str = "", strategy: str = "",
                    attempt_id: int | None = None,
                    metadata: dict | None = None) -> BranchRecord:
        sid = str(session_id or "")
        name = self._safe_branch_name(new_branch)
        if not name:
            raise ValueError("branch name is empty")
        cp_link = str(checkpoint_id or from_checkpoint_id or "").strip()
        # Resolve the fork point under the lock, then create the worktree
        # OUTSIDE it: `worktree.create` runs git subprocesses and must never
        # run while the store lock (or a transaction) is held.
        with self._lock:
            sess = self.get_session(sid)
            if sess is None:
                raise ValueError(f"no such session: {session_id!r}")
            fork_turn = None
            fork_id = str(from_turn_id or "").strip()
            if fork_id:
                fork_turn = self.get_turn(fork_id)
                if fork_turn is None or fork_turn.session_id != sid:
                    raise ValueError(f"no such turn {fork_id!r} in session {sid!r}")
            elif cp_link:
                # A checkpoint-linked branch forks from the turn that recorded
                # that checkpoint when one exists in this session.
                with self._lock:
                    rows = self._conn.execute(
                        "SELECT * FROM turns WHERE session_id = ?"
                        " AND checkpoint_id = ? ORDER BY seq DESC LIMIT 1",
                        (sid, cp_link)).fetchall()
                if rows:
                    fork_turn = self._turn_from_row(rows[0])
            if fork_turn is not None and not cp_link \
                    and getattr(fork_turn, "checkpoint_id", ""):
                cp_link = str(fork_turn.checkpoint_id)
            if fork_turn is None and not cp_link:
                # `/fork NAME` without a turn id starts at the active branch's
                # current head (docs/USAGE.md), not at an empty context.
                branch = self._get_branch(sid, sess.active_branch)
                head_id = (branch.head_turn_id if branch is not None
                           else sess.head_turn_id)
                if head_id:
                    fork_turn = self.get_turn(head_id)
                    if fork_turn is not None and fork_turn.session_id != sid:
                        fork_turn = None
                if fork_turn is not None and not cp_link \
                        and getattr(fork_turn, "checkpoint_id", ""):
                    cp_link = str(fork_turn.checkpoint_id)
            parent_branch = fork_turn.branch_name if fork_turn else sess.active_branch
            head = fork_turn.turn_id if fork_turn else None
            existing = self.list_branches(sid)
            next_attempt = max(
                [int(getattr(b, "attempt_id", 1) or 1) for b in existing]
                or [1]) + 1
            if attempt_id is None:
                chosen_attempt = next_attempt
            else:
                try:
                    chosen_attempt = max(1, int(attempt_id))
                except (TypeError, ValueError):
                    chosen_attempt = next_attempt
        now = _now()
        worktree_path = ""
        worktree_branch = ""
        if create_worktree and self.root is not None:
            try:
                from . import worktree
                wt_path = worktree.create(self.root, name)
                worktree_path = str(wt_path.resolve())
                worktree_branch = f"pedacito/{name}"
            except (OSError, ValueError, RuntimeError) as exc:
                # A worktree is best-effort: the branch is still recorded.
                logger.debug("Could not create session worktree: %s", exc)
                worktree_path = ""
                worktree_branch = ""
        branch_meta = dict(metadata or {})
        if cp_link:
            branch_meta.setdefault("checkpoint_id", cp_link)
        with self.write_transaction():
            self._conn.execute(
                "INSERT INTO branches(session_id, branch_name, head_turn_id,"
                " parent_branch, fork_turn_id, summary, worktree_path,"
                " worktree_branch, created_at, checkpoint_id, model, strategy,"
                " attempt_id, metadata_json)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(session_id, branch_name) DO UPDATE SET"
                " head_turn_id = excluded.head_turn_id,"
                " parent_branch = excluded.parent_branch,"
                " fork_turn_id = excluded.fork_turn_id,"
                " summary = excluded.summary,"
                " worktree_path = excluded.worktree_path,"
                " worktree_branch = excluded.worktree_branch,"
                " checkpoint_id = excluded.checkpoint_id,"
                " model = excluded.model,"
                " strategy = excluded.strategy,"
                " attempt_id = excluded.attempt_id,"
                " metadata_json = excluded.metadata_json",
                (sid, name, head, parent_branch,
                 fork_turn.turn_id if fork_turn else None,
                 self._redact(str(summary or "")), worktree_path,
                 worktree_branch, now, cp_link,
                 str(model or ""), str(strategy or ""),
                 int(chosen_attempt),
                 self._redact_json(branch_meta)))
        return self._get_branch(sid, name)  # type: ignore[return-value]

    def fork_branch_from_checkpoint(self, session_id: str, checkpoint_id: str,
                                    new_branch: str = "", *,
                                    from_turn_id: str | None = None,
                                    summary: str = "", create_worktree: bool = False,
                                    model: str = "", strategy: str = "",
                                    attempt_id: int | None = None,
                                    metadata: dict | None = None) -> BranchRecord:
        """Create a conversation branch explicitly linked to a checkpoint."""
        cid = str(checkpoint_id or "").strip()
        if not cid:
            raise ValueError("checkpoint_id is required")
        name = str(new_branch or "").strip()
        if not name:
            name = f"checkpoint-{cid}"
        return self.fork_branch(
            session_id, name, from_turn_id=from_turn_id, summary=summary,
            create_worktree=create_worktree, checkpoint_id=cid,
            model=model, strategy=strategy, attempt_id=attempt_id,
            metadata=metadata)

    create_branch_from_checkpoint = fork_branch_from_checkpoint
    fork_from_checkpoint = fork_branch_from_checkpoint

    def get_branch(self, session_id: str, branch_name: str
                   ) -> BranchRecord | None:
        return self._get_branch(str(session_id or ""),
                                str(branch_name or ""))

    def branch_at_checkpoint(self, checkpoint_id: str, session_id: str = ""
                             ) -> BranchRecord | None:
        rows = self.branches_for_checkpoint(checkpoint_id,
                                            session_id=session_id or None)
        return rows[0] if rows else None

    def link_branch_checkpoint(self, session_id: str, branch_name: str,
                               checkpoint_id: str, *,
                               model: str | None = None,
                               strategy: str | None = None) -> bool:
        """Attach/replace the checkpoint link on an existing branch row."""
        sid = str(session_id or "")
        name = self._safe_branch_name(branch_name)
        cid = str(checkpoint_id or "").strip()
        if not sid or not name:
            return False
        sets = ["checkpoint_id = ?"]
        params: list[Any] = [cid]
        if model is not None:
            sets.append("model = ?")
            params.append(str(model or ""))
        if strategy is not None:
            sets.append("strategy = ?")
            params.append(str(strategy or ""))
        params.extend([sid, name])
        with self.write_transaction():
            cur = self._conn.execute(
                f"UPDATE branches SET {', '.join(sets)}"
                " WHERE session_id = ? AND branch_name = ?", tuple(params))
            return bool(cur.rowcount)

    set_branch_checkpoint = link_branch_checkpoint

    def branches_for_checkpoint(self, checkpoint_id: str,
                                session_id: str | None = None
                                ) -> list[BranchRecord]:
        cid = str(checkpoint_id or "").strip()
        if not cid or self._missing:
            return []
        with self._lock:
            if session_id:
                rows = self._conn.execute(
                    "SELECT * FROM branches WHERE checkpoint_id = ?"
                    " AND session_id = ? ORDER BY created_at ASC, rowid ASC",
                    (cid, str(session_id))).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM branches WHERE checkpoint_id = ?"
                    " ORDER BY created_at ASC, rowid ASC", (cid,)).fetchall()
        return [b for b in (self._branch_from_row(r) for r in rows)
                if b is not None]

    # -- attempt comparison & explicit model/strategy retry (Slice 16B) ---
    def _attempt_view(self, session_id: str, target: Any) -> dict[str, Any]:
        """Normalise a branch / turn / session / checkpoint / dict into one
        comparable attempt record."""
        if isinstance(target, BranchRecord):
            branch = target
            turns = self.lineage(branch.session_id, branch_name=branch.branch_name)
            model = branch.model or next(
                (t.model for t in reversed(turns) if t.model), "")
            strategy = branch.strategy or next(
                (str(t.metadata.get("strategy") or "")
                 for t in reversed(turns)
                 if t.metadata.get("strategy")), "")
            profile = next(
                (t.profile for t in reversed(turns) if t.profile), "")
            if not profile:
                profile = str(branch.metadata.get("profile") or "")
            checkpoint_id = branch.checkpoint_id or next(
                (t.checkpoint_id for t in reversed(turns) if t.checkpoint_id),
                "")
            return self._attempt_view_dict(
                f"branch:{branch.branch_name}", turns,
                model=model, strategy=strategy, profile=profile,
                checkpoint_id=checkpoint_id,
                attempt_id=branch.attempt_id,
                branch=branch.branch_name, session_id=branch.session_id,
                status="forked" if branch.fork_turn_id else "active",
                metadata=dict(branch.metadata))
        if isinstance(target, TurnNode):
            turn = target
            return self._attempt_view_dict(
                f"turn:{turn.turn_id}", [turn], model=turn.model,
                strategy=str(turn.metadata.get("strategy") or ""),
                profile=turn.profile, checkpoint_id=turn.checkpoint_id,
                attempt_id=int(turn.metadata.get("attempt_id") or 1),
                branch=turn.branch_name, session_id=turn.session_id,
                status=str(turn.metadata.get("status") or ""),
                metadata=dict(turn.metadata))
        if isinstance(target, SessionRecord):
            branch = self._get_branch(target.session_id, target.active_branch)
            if branch is not None:
                return self._attempt_view(target.session_id, branch)
            turns = self.lineage(target.session_id)
            return self._attempt_view_dict(
                f"session:{target.session_id}", turns,
                session_id=target.session_id, branch=target.active_branch,
                metadata=dict(target.metadata))
        if isinstance(target, dict):
            data = dict(target)
            data.setdefault("id", str(data.get("attempt_id")
                                       or data.get("branch") or "attempt"))
            data.setdefault("text", str(data.get("outcome")
                                        or data.get("content") or ""))
            data.setdefault("differences", {})
            return data
        if target is None:
            return {"id": "", "text": "", "model": "", "strategy": "",
                    "checkpoint_id": "", "turn_ids": [], "differences": {}}
        if isinstance(target, int):
            matches = [b for b in self.list_branches(session_id)
                       if int(b.attempt_id) == target]
            if matches:
                return self._attempt_view(session_id, matches[-1])
        text = str(target)
        for branch in self.list_branches(session_id):
            if branch.branch_name == text:
                return self._attempt_view(session_id, branch)
        turn = self.get_turn(text)
        if turn is not None and turn.session_id == session_id:
            return self._attempt_view(session_id, turn)
        # checkpoint id: prefer a linked branch, then a turn carrying it
        linked = self.branches_for_checkpoint(text, session_id=session_id)
        if linked:
            view = self._attempt_view(session_id, linked[0])
            view["checkpoint_id"] = text
            return view
        for t in self.list_turns(session_id):
            if t.checkpoint_id == text:
                view = self._attempt_view(session_id, t)
                view["checkpoint_id"] = text
                return view
        other = self.get_session(text)
        if other is not None:
            return self._attempt_view(other.session_id, other)
        return {"id": text, "branch": "", "session_id": session_id,
                "checkpoint_id": text, "model": "", "strategy": "",
                "profile": "", "turn_ids": [], "text": "",
                "tokens_in": 0, "tokens_out": 0, "cost_usd": 0.0,
                "metadata": {}, "status": "", "differences": {}}

    @staticmethod
    def _attempt_view_dict(
        ident: str, turns: list[TurnNode], *, model: str = "",
        strategy: str = "", profile: str = "", checkpoint_id: str = "",
        attempt_id: int = 1, branch: str = "", session_id: str = "",
        status: str = "", metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        last_text = ""
        if turns:
            last_text = str(turns[-1].content or "")
        return {
            "id": ident,
            "attempt_id": int(attempt_id or 1),
            "session_id": session_id,
            "branch": branch,
            "checkpoint_id": str(checkpoint_id or ""),
            "model": str(model or ""),
            "strategy": str(strategy or ""),
            "profile": str(profile or ""),
            "turn_ids": [t.turn_id for t in turns],
            "roles": [t.role for t in turns],
            "text": last_text,
            "tokens_in": sum(int(t.tokens_in or 0) for t in turns),
            "tokens_out": sum(int(t.tokens_out or 0) for t in turns),
            "cost_usd": sum(float(t.cost_usd or 0.0) for t in turns),
            "status": status,
            "metadata": dict(metadata or {}),
        }

    def compare_attempts(self, session_id: str, attempt_a: Any = None,
                         attempt_b: Any = None) -> dict[str, Any]:
        """Compare two conversation branches / attempts side by side.

        The result is read-only: no branch, turn or checkpoint is modified.
        Returns normalised ``attempt_a``/``attempt_b`` views plus per-field
        differences and a unified-diff of the final texts.  Also accepts the
        two-argument form ``compare_attempts(branch_a, branch_b)``.
        """
        import difflib
        if attempt_b is None and attempt_a is not None:
            # called with (attempt_a, attempt_b): infer the session id
            attempt_b = attempt_a
            attempt_a = session_id
            sid = ""
            for cand in (attempt_a, attempt_b):
                sid = str(
                    (cand.get("session_id") if isinstance(cand, dict) else "")
                    or getattr(cand, "session_id", "") or "")
                if sid:
                    break
        else:
            sid = str(session_id or "")
        a = self._attempt_view(sid, attempt_a)
        b = self._attempt_view(sid, attempt_b)
        keys = ("model", "strategy", "profile", "checkpoint_id",
                "status", "tokens_in", "tokens_out", "cost_usd",
                "turn_ids", "text")
        differences: dict[str, Any] = {}
        for key in keys:
            if a.get(key) != b.get(key):
                differences[key] = {"a": a.get(key), "b": b.get(key)}
        if a.get("metadata") != b.get("metadata"):
            differences["metadata"] = {"a": a.get("metadata"),
                                       "b": b.get("metadata")}
        diff_lines = list(difflib.unified_diff(
            str(a.get("text") or "").splitlines(keepends=True),
            str(b.get("text") or "").splitlines(keepends=True),
            fromfile="attempt-a", tofile="attempt-b"))
        return {
            "ok": True,
            "session_id": sid,
            "attempt_a": a,
            "attempt_b": b,
            "a": a,
            "b": b,
            "same_model": a.get("model") == b.get("model"),
            "same_strategy": a.get("strategy") == b.get("strategy"),
            "same_checkpoint": (
                a.get("checkpoint_id") == b.get("checkpoint_id")),
            "same_outcome": a.get("text") == b.get("text"),
            "changed": bool(differences),
            "differences": differences,
            "diff": "".join(diff_lines),
            "fields": {key: {"a": a.get(key), "b": b.get(key)}
                       for key in keys},
        }

    compare_branches = compare_attempts

    def list_attempts(self, session_id: str) -> list[dict[str, Any]]:
        """Every branch of a session as an attempt view (newest attempt last)."""
        views = [self._attempt_view(session_id, b)
                 for b in self.list_branches(session_id)]
        views.sort(key=lambda v: int(v.get("attempt_id") or 1))
        return views

    def retry_attempt(self, session_id: str, *, from_turn_id: str | None = None,
                      from_branch: str | None = None,
                      checkpoint_id: str = "", model: str = "",
                      strategy: str = "", profile: str = "",
                      new_branch: str = "", route: Any = None,
                      available_routes: Any = None,
                      authorized_routes: Any = None,
                      unauthorized_routes: Any = None,
                      route_available: Any = None,
                      route_authorized: Any = None,
                      summary: str = "",
                      metadata: dict | None = None) -> BranchRecord:
        """Explicit model/strategy retry that NEVER mutates prior history.

        A new branch row (a new attempt) is appended from the source turn or
        checkpoint; the source branch's turns and checkpoint links stay
        byte-for-byte unchanged.  Unavailable or unauthorized routes are
        rejected with ``ValueError`` before any row is written.
        """
        from . import steering as _steering
        if not model and not strategy and route is None:
            raise ValueError("explicit retry requires a model or strategy route")
        ok, reason = _steering.validate_route(
            route, model=model, strategy=strategy,
            available_routes=available_routes,
            authorized_routes=authorized_routes,
            unauthorized_routes=unauthorized_routes,
            route_available=route_available,
            route_authorized=route_authorized)
        if not ok:
            raise ValueError(reason)
        sid = str(session_id or "")
        sess = self.get_session(sid)
        if sess is None:
            raise ValueError(f"no such session: {session_id!r}")
        source_branch_name = (str(from_branch or "").strip()
                              or sess.active_branch)
        source_branch = self._get_branch(sid, source_branch_name)
        cp_link = str(checkpoint_id or "").strip()
        if not cp_link and source_branch is not None:
            cp_link = str(source_branch.checkpoint_id or "")
        source_turn_id = str(from_turn_id or "").strip()
        if not source_turn_id and source_branch is not None:
            if cp_link:
                for t in reversed(self.lineage(
                        sid, branch_name=source_branch.branch_name)):
                    if t.checkpoint_id == cp_link:
                        source_turn_id = t.turn_id
                        break
            if not source_turn_id and source_branch.head_turn_id:
                source_turn_id = str(source_branch.head_turn_id)
        if not source_turn_id and source_branch is not None \
                and source_branch.fork_turn_id:
            source_turn_id = str(source_branch.fork_turn_id)
        next_attempt = max(
            [int(getattr(b, "attempt_id", 1) or 1)
             for b in self.list_branches(sid)] or [1]) + 1
        name = str(new_branch or "").strip() or f"attempt-{next_attempt}"
        attempt_meta = dict(metadata or {})
        attempt_meta.update({
            "retry_of": source_branch_name,
            "parent_attempt_id": (int(source_branch.attempt_id)
                                  if source_branch is not None else 1),
            "explicit": True,
            "history_preserved": True,
            "route": route if isinstance(route, (dict, str)) else None,
        })
        if profile:
            attempt_meta["profile"] = str(profile)
        return self.fork_branch(
            sid, name, from_turn_id=source_turn_id or None,
            summary=(summary or f"retry of {source_branch_name}"),
            checkpoint_id=cp_link, model=str(model or ""),
            strategy=str(strategy or ""), attempt_id=next_attempt,
            metadata=attempt_meta)

    retry = retry_attempt

    # -- persistent hunk revisions (append-only) ---------------------------
    def record_hunk(self, hunk_id: str, *, session_id: str = "",
                    file: str = "", before: str = "", after: str = "",
                    requirement_id: str = "",
                    metadata: dict | None = None) -> dict[str, Any]:
        sid = str(session_id or "")
        hid = str(hunk_id or "").strip()
        if not hid:
            return {"ok": False, "status": "rejected",
                    "reason": "missing_hunk_id"}
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM hunk_revisions"
                " WHERE session_id = ? AND hunk_id = ?",
                (sid, hid)).fetchone()
            current = int(row[0] or 0) if row else 0
        if current:
            return self.revise_hunk(
                hunk_id, session_id=sid, before=before, after=after,
                file=file, base_revision=current,
                requirement_id=requirement_id, metadata=metadata)
        with self.write_transaction():
            self._conn.execute(
                "INSERT INTO hunk_revisions(session_id, hunk_id, revision,"
                " base_revision, file, before_text, after_text,"
                " requirement_id, reason, status, created_at, metadata_json)"
                " VALUES (?, ?, 1, 0, ?, ?, ?, ?, '', 'recorded', ?, ?)",
                (sid, hid, str(file or ""), str(before or ""),
                 str(after or ""), str(requirement_id or ""), _now(),
                 self._redact_json(dict(metadata or {}))))
        out = self.get_hunk_revision(sid, hid, 1)
        return {**(out or {}), "ok": True, "status": "recorded"}

    record_hunk_revision = record_hunk

    def revise_hunk(self, hunk_id: str, *, session_id: str = "",
                    before: str | None = None, after: str | None = None,
                    original: str | None = None, revised: str | None = None,
                    file: str = "", base_revision: int | None = None,
                    reason: str = "", requirement_id: str = "",
                    metadata: dict | None = None,
                    strict: bool = False) -> dict[str, Any]:
        sid = str(session_id or "")
        hid = str(hunk_id or "").strip()
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM hunk_revisions WHERE session_id = ?"
                " AND hunk_id = ? ORDER BY revision ASC", (sid, hid)).fetchall()
            current = len(rows)
        if base_revision is None and current:
            base_revision = current
        if base_revision is not None:
            try:
                base = int(base_revision)
            except (TypeError, ValueError):
                out = {"ok": False, "status": "rejected",
                       "reason": "malformed_hunk_revision",
                       "hunk_id": hid, "current_revision": current}
                if strict:
                    raise ValueError(str(out["reason"]))
                return out
            if base != current:
                stale = base < current
                out = {
                    "ok": False, "status": "rejected",
                    "reason": ("stale_hunk_revision" if stale
                               else "unknown_hunk_revision"),
                    "hunk_id": hid, "base_revision": base,
                    "revision": current}
                if strict:
                    raise ValueError(str(out["reason"]))
                return out
        last = rows[-1] if rows else None
        new_before = (before if before is not None
                      else original if original is not None
                      else (str(last["after_text"]) if last else ""))
        new_after = (after if after is not None
                     else revised if revised is not None
                     else (str(last["after_text"]) if last else ""))
        meta = dict(metadata or {})
        with self.write_transaction():
            self._conn.execute(
                "INSERT INTO hunk_revisions(session_id, hunk_id, revision,"
                " base_revision, file, before_text, after_text,"
                " requirement_id, reason, status, created_at, metadata_json)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'revised', ?, ?)",
                (sid, hid, current + 1, current,
                 str(file or (str(last["file"]) if last else "")),
                 str(new_before or ""), str(new_after or ""),
                 str(requirement_id
                     or (str(last["requirement_id"]) if last else "")),
                 str(reason or ""), _now(), self._redact_json(meta)))
        out = self.get_hunk_revision(sid, hid, current + 1)
        return {**(out or {}), "ok": True, "status": "revised"}

    def hunk_revisions(self, hunk_id: str = "",
                       session_id: str | None = None) -> list[dict[str, Any]]:
        if self._missing:
            return []
        clauses = []
        params: list[Any] = []
        if session_id is not None:
            clauses.append("session_id = ?")
            params.append(str(session_id or ""))
        if hunk_id:
            clauses.append("hunk_id = ?")
            params.append(str(hunk_id))
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM hunk_revisions" + where
                + " ORDER BY created_at ASC, session_id ASC, hunk_id ASC,"
                  " revision ASC", tuple(params)).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            try:
                meta = json.loads(row["metadata_json"] or "{}")
            except (TypeError, ValueError):
                meta = {}
            out.append({
                "session_id": str(row["session_id"]),
                "hunk_id": str(row["hunk_id"]),
                "revision": int(row["revision"]),
                "base_revision": int(row["base_revision"]),
                "file": str(row["file"]),
                "before": str(row["before_text"]),
                "after": str(row["after_text"]),
                "original": str(row["before_text"]),
                "revised": str(row["after_text"]),
                "requirement_id": str(row["requirement_id"]),
                "reason": str(row["reason"]),
                "status": str(row["status"]),
                "created_at": float(row["created_at"]),
                "metadata": meta if isinstance(meta, dict) else {},
            })
        return out

    def get_hunk_revision(self, session_id: str, hunk_id: str,
                          revision: Any = None) -> dict[str, Any] | None:
        rows = self.hunk_revisions(hunk_id=hunk_id, session_id=session_id)
        if not rows:
            return None
        if revision is None:
            return rows[-1]
        try:
            want = int(revision)
        except (TypeError, ValueError):
            return None
        for row in rows:
            if int(row.get("revision") or 0) == want:
                return row
        return None

    def current_hunk_revision(self, hunk_id: str,
                              session_id: str = "") -> int:
        return len(self.hunk_revisions(hunk_id=hunk_id, session_id=session_id))

    def diff_hunk_revisions(self, hunk_id: str, rev_a: Any = None,
                            rev_b: Any = None, *, session_id: str = ""
                            ) -> dict[str, Any]:
        import difflib
        rows = self.hunk_revisions(hunk_id=hunk_id, session_id=session_id)
        def _pick(rev):
            if rev is None:
                return None
            try:
                want = int(rev)
            except (TypeError, ValueError):
                return None
            return next((r for r in rows
                         if int(r.get("revision") or 0) == want), None)
        a = _pick(rev_a) if rev_a is not None else (
            rows[-2] if len(rows) >= 2 else None)
        b = _pick(rev_b) if rev_b is not None else (rows[-1] if rows else None)
        old_text = str((a or {}).get("after") or "")
        new_text = str((b or {}).get("after") or "")
        diff = "".join(difflib.unified_diff(
            old_text.splitlines(keepends=True),
            new_text.splitlines(keepends=True),
            fromfile=f"{hunk_id}@{(a or {}).get('revision', '?')}",
            tofile=f"{hunk_id}@{(b or {}).get('revision', '?')}"))
        return {"hunk_id": str(hunk_id), "a": a, "b": b,
                "revision_a": (a or {}).get("revision"),
                "revision_b": (b or {}).get("revision"),
                "diff": diff, "changed": old_text != new_text}

    # -- durable staged reviews (WP02) ---------------------------------------
    # One data-only record per (session, review, revision): identity, base
    # hashes, hunk ids, selection state, replacement data and lifecycle. The
    # payload is the proposal itself and is stored UNREDACTED on purpose --
    # replacement text must round-trip byte-exactly for a revalidated accept
    # -- and the database is private project state, exactly like the GUI's
    # pending-review JSON. Executable callbacks never enter it.

    @staticmethod
    def _staged_review_content(record: dict[str, Any]) -> str:
        """Canonical JSON of a record's PROPOSAL content, for idempotency
        compares. `expires_at` (a refreshed review window) and `revision`
        (the authoritative row counter) are excluded: neither is a content
        change, and a replayed revise must not append a duplicate revision
        because of them."""
        stable = {k: v for k, v in record.items()
                  if k not in ("expires_at", "revision")}
        return json.dumps(stable, sort_keys=True, ensure_ascii=False,
                          default=str)

    @classmethod
    def _staged_review_same(cls, record: dict[str, Any],
                            stored_json: Any) -> bool:
        """True when a proposed record carries the same proposal content as
        the stored record JSON (both normalized through `_staged_review_content`)."""
        try:
            stored = json.loads(stored_json or "{}")
        except (TypeError, ValueError):
            return False
        if not isinstance(stored, dict):
            return False
        return cls._staged_review_content(record) == \
            cls._staged_review_content(stored)

    @staticmethod
    def _staged_review_rejection(reason: str, **extra: Any) -> dict[str, Any]:
        out = {"ok": False, "status": "rejected", "reason": str(reason)}
        out.update(extra)
        return out

    def _staged_review_row(self, session_id: str, review_id: str,
                           revision: Any = None):
        """One row (or the latest) for (session, review); caller holds the
        store lock. `revision=None` means the highest revision."""
        if revision is None:
            row = self._conn.execute(
                "SELECT * FROM staged_reviews"
                " WHERE session_id = ? AND review_id = ?"
                " ORDER BY revision DESC LIMIT 1",
                (session_id, review_id)).fetchone()
        else:
            try:
                want = int(revision)
            except (TypeError, ValueError):
                return None
            row = self._conn.execute(
                "SELECT * FROM staged_reviews"
                " WHERE session_id = ? AND review_id = ? AND revision = ?",
                (session_id, review_id, want)).fetchone()
        return row

    def _staged_review_envelope(self, row: sqlite3.Row) -> dict[str, Any]:
        try:
            record = json.loads(row["record_json"] or "{}")
        except (TypeError, ValueError):
            record = {}
        if not isinstance(record, dict):
            record = {}
        decided_at = row["decided_at"]
        return {
            "ok": True,
            "session_id": str(row["session_id"]),
            "review_id": str(row["review_id"]),
            "revision": int(row["revision"]),
            "status": str(row["status"]),
            "version": int(row["record_version"]),
            "record": record,
            "created_at": float(row["created_at"]),
            "expires_at": float(row["expires_at"] or 0.0),
            "updated_at": float(row["updated_at"]),
            "decided_at": float(decided_at) if decided_at is not None else None,
        }

    @staticmethod
    def _staged_review_record_error(record: Any, session_id: str,
                                    review_id: str) -> dict[str, Any] | None:
        """Reject a record that is not a durable WP02 staged-review payload.

        Returns None when the record is acceptable, else the rejection dict.
        """
        if not isinstance(record, dict):
            return {"ok": False, "status": "rejected",
                    "reason": "record_must_be_an_object"}
        version = record.get("version")
        try:
            version = int(version)
        except (TypeError, ValueError):
            version = None
        if version != STAGED_REVIEW_SCHEMA_VERSION:
            return {"ok": False, "status": "rejected",
                    "reason": "unsupported_record_version",
                    "version": version}
        if str(record.get("review_id") or "") != str(review_id or ""):
            return {"ok": False, "status": "rejected",
                    "reason": "review_identity_mismatch"}
        if str(record.get("session_id") or "") != str(session_id or ""):
            return {"ok": False, "status": "rejected",
                    "reason": "session_identity_mismatch"}
        return None

    def stage_staged_review(self, session_id: str, review_id: str,
                            record: dict[str, Any], *,
                            created_at: float | None = None,
                            expires_at: float = 0.0) -> dict[str, Any]:
        """Durably stage one review record (revision 1, status `pending`).

        Idempotent: staging the very same content again returns the existing
        record unchanged, so a retried process never duplicates or overwrites
        a staged review. Staging DIFFERENT content under the same
        (session_id, review_id) is rejected -- a replacement proposal is an
        explicit :meth:`revise_staged_review`, never a silent re-stage.
        """
        sid = str(session_id or "").strip()
        rid = str(review_id or "").strip()
        if not sid or not rid:
            return self._staged_review_rejection(
                "missing_staged_review_identity")
        if self._missing:
            return self._staged_review_rejection("store_unavailable")
        bad = self._staged_review_record_error(record, sid, rid)
        if bad is not None:
            return bad
        now = _now()
        stamp = float(created_at) if created_at is not None else now
        expiry = float(expires_at or 0.0)
        with self.write_transaction():
            existing = self._staged_review_row(sid, rid)
            if existing is not None:
                if self._staged_review_same(record,
                                            existing["record_json"]):
                    out = self._staged_review_envelope(existing)
                    return {**out, "ok": True, "status": "unchanged"}
                return self._staged_review_rejection(
                    "review_already_staged",
                    review_id=rid, revision=int(existing["revision"]),
                    status=str(existing["status"]))
            self._conn.execute(
                "INSERT INTO staged_reviews(session_id, review_id, revision,"
                " status, record_version, record_json, created_at,"
                " expires_at, updated_at, decided_at)"
                " VALUES (?, ?, 1, 'pending', ?, ?, ?, ?, ?, NULL)",
                (sid, rid, STAGED_REVIEW_SCHEMA_VERSION,
                 json.dumps(record, sort_keys=True, ensure_ascii=False,
                            default=str),
                 stamp, expiry, now))
            row = self._staged_review_row(sid, rid, 1)
        out = self._staged_review_envelope(row)
        return {**out, "ok": True, "status": "recorded"}

    record_staged_review = stage_staged_review

    def revise_staged_review(self, session_id: str, review_id: str,
                             record: dict[str, Any], *,
                             base_revision: int | None = None) -> dict[str, Any]:
        """Add a new revision of a pending staged review (WP02).

        History is never mutated: the previous revision keeps its record and
        only flips to `superseded`. Optimistic concurrency mirrors
        :meth:`revise_hunk` -- an explicit `base_revision` that is no longer
        current is rejected (`stale_review_revision` /
        `unknown_review_revision`). Idempotent: revising with content equal
        to the current revision returns it unchanged instead of appending a
        duplicate. A decided review is never revised.
        """
        sid = str(session_id or "").strip()
        rid = str(review_id or "").strip()
        if not sid or not rid:
            return self._staged_review_rejection(
                "missing_staged_review_identity")
        if self._missing:
            return self._staged_review_rejection("store_unavailable")
        bad = self._staged_review_record_error(record, sid, rid)
        if bad is not None:
            return bad
        now = _now()
        with self.write_transaction():
            rows = self._conn.execute(
                "SELECT * FROM staged_reviews WHERE session_id = ?"
                " AND review_id = ? ORDER BY revision ASC",
                (sid, rid)).fetchall()
            if not rows:
                return self._staged_review_rejection("unknown_review",
                                                     review_id=rid)
            current = int(rows[-1]["revision"])
            latest = rows[-1]
            if str(latest["status"]) not in ("pending", "stale"):
                return self._staged_review_rejection(
                    "review_already_decided", review_id=rid,
                    revision=current, status=str(latest["status"]))
            if base_revision is not None:
                try:
                    base = int(base_revision)
                except (TypeError, ValueError):
                    return self._staged_review_rejection(
                        "malformed_review_revision", review_id=rid,
                        current_revision=current)
                if base != current:
                    return self._staged_review_rejection(
                        "stale_review_revision" if base < current
                        else "unknown_review_revision",
                        review_id=rid, base_revision=base,
                        revision=current)
            if self._staged_review_same(record, latest["record_json"]):
                out = self._staged_review_envelope(latest)
                return {**out, "ok": True, "status": "unchanged"}
            revision = current + 1
            self._conn.execute(
                "UPDATE staged_reviews SET status = 'superseded',"
                " updated_at = ? WHERE session_id = ? AND review_id = ?"
                " AND revision = ?",
                (now, sid, rid, current))
            self._conn.execute(
                "INSERT INTO staged_reviews(session_id, review_id, revision,"
                " status, record_version, record_json, created_at,"
                " expires_at, updated_at, decided_at)"
                " VALUES (?, ?, ?, 'pending', ?, ?, ?, ?, ?, NULL)",
                (sid, rid, revision, STAGED_REVIEW_SCHEMA_VERSION,
                 json.dumps(record, sort_keys=True, ensure_ascii=False,
                            default=str),
                 float(latest["created_at"]),
                 float(latest["expires_at"] or 0.0), now))
            row = self._staged_review_row(sid, rid, revision)
        out = self._staged_review_envelope(row)
        return {**out, "ok": True, "status": "revised"}

    def get_staged_review(self, session_id: str, review_id: str, *,
                          revision: Any = None) -> dict[str, Any] | None:
        """One staged-review envelope (latest revision unless `revision`)."""
        sid = str(session_id or "").strip()
        rid = str(review_id or "").strip()
        if self._missing or not sid or not rid:
            return None
        with self._lock:
            row = self._staged_review_row(sid, rid, revision)
            return self._staged_review_envelope(row) if row is not None \
                else None

    load_staged_review = get_staged_review

    def list_staged_reviews(self, session_id: str = "", *,
                            status: str = "",
                            include_superseded: bool = False
                            ) -> list[dict[str, Any]]:
        """Staged-review envelopes, oldest first.

        `session_id=""` lists every session; `status` filters one lifecycle
        state. Superseded history rows are excluded unless explicitly asked
        for (recovery only cares about live records).
        """
        if self._missing:
            return []
        clauses: list[str] = []
        params: list[Any] = []
        sid = str(session_id or "").strip()
        if sid:
            clauses.append("session_id = ?")
            params.append(sid)
        want = str(status or "").strip()
        if want:
            if want not in STAGED_REVIEW_STATUSES:
                return []
            clauses.append("status = ?")
            params.append(want)
        if not include_superseded and not want:
            clauses.append("status != 'superseded'")
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM staged_reviews" + where
                + " ORDER BY created_at ASC, session_id ASC, review_id ASC,"
                  " revision ASC", tuple(params)).fetchall()
        return [self._staged_review_envelope(row) for row in rows]

    def decide_staged_review(self, session_id: str, review_id: str,
                             status: str, *, detail: str = "",
                             revision: Any = None,
                             record_patch: dict[str, Any] | None = None,
                             effect: dict[str, Any] | None = None,
                             decided_at: float | None = None) -> dict[str, Any]:
        """Move one staged review through its lifecycle (WP02).

        Valid terminal states: `applied`, `cancelled`, `expired`, `stale`.
        Idempotent: deciding the same terminal state again returns the
        existing record unchanged, so a replayed accept/reject never
        re-records or mutates history. A review already decided to a
        DIFFERENT state is rejected (`review_already_decided`). The record
        payload is updated in place with `record_patch` (final selection
        state and replacement data) and the effect receipt identity, so
        recovery can see exactly what landed without replaying it.
        """
        sid = str(session_id or "").strip()
        rid = str(review_id or "").strip()
        want = str(status or "").strip().lower()
        if want not in _STAGED_REVIEW_DECIDED:
            return self._staged_review_rejection("unknown_staged_review_status",
                                                 status=status)
        if not sid or not rid:
            return self._staged_review_rejection(
                "missing_staged_review_identity")
        if self._missing:
            return self._staged_review_rejection("store_unavailable")
        now = _now()
        stamp = float(decided_at) if decided_at is not None else now
        with self.write_transaction():
            row = self._staged_review_row(sid, rid, revision)
            if row is None:
                return self._staged_review_rejection("unknown_review",
                                                     review_id=rid)
            current = str(row["status"])
            if current == want:
                out = self._staged_review_envelope(row)
                return {**out, "ok": True, "status": "unchanged"}
            if current == "superseded":
                return self._staged_review_rejection(
                    "review_superseded", review_id=rid,
                    revision=int(row["revision"]))
            if current in _STAGED_REVIEW_DECIDED:
                return self._staged_review_rejection(
                    "review_already_decided", review_id=rid,
                    revision=int(row["revision"]), status=current)
            try:
                record = json.loads(row["record_json"] or "{}")
            except (TypeError, ValueError):
                record = {}
            if not isinstance(record, dict):
                record = {}
            if isinstance(record_patch, dict):
                record.update(copy.deepcopy(record_patch))
            record["status"] = want
            record["detail"] = str(detail or "")
            record["decided_at"] = stamp
            if effect is not None:
                record["effect"] = copy.deepcopy(effect)
            self._conn.execute(
                "UPDATE staged_reviews SET status = ?, record_json = ?,"
                " updated_at = ?, decided_at = ?"
                " WHERE session_id = ? AND review_id = ? AND revision = ?",
                (want,
                 json.dumps(record, sort_keys=True, ensure_ascii=False,
                            default=str),
                 now, stamp, sid, rid, int(row["revision"])))
            row = self._staged_review_row(sid, rid, int(row["revision"]))
        out = self._staged_review_envelope(row)
        return {**out, "ok": True, "status": "decided"}

    resolve_staged_review = decide_staged_review

    def switch_branch(self, session_id: str, branch_name: str) -> BranchRecord:
        sid = str(session_id or "")
        name = self._safe_branch_name(branch_name)
        with self._lock:
            sess = self.get_session(sid)
            if sess is None:
                raise ValueError(f"no such session: {session_id!r}")
            b = self._get_branch(sid, name)
            if b is None:
                raise ValueError(f"no such branch {name!r} in session {sid!r}")
            with self.write_transaction():
                self._conn.execute(
                    "UPDATE sessions SET active_branch = ?, head_turn_id = ?,"
                    " updated_at = ? WHERE session_id = ?",
                    (name, b.head_turn_id, _now(), sid))
        return b

    def clone_session(self, session_id: str, *, from_turn_id: str | None = None,
                      title: str = "") -> SessionRecord:
        sid = str(session_id or "")
        src = self.get_session(sid)
        if src is None:
            raise ValueError(f"no such session: {session_id!r}")
        chain = self.lineage(sid, turn_id=from_turn_id)
        new_sid = new_session_id()
        new_title = (self._redact(str(title or "").strip())
                     or self._redact(f"{src.title} (clone)"))
        with self._lock:
            # WP-9004: ONE BEGIN IMMEDIATE transaction for the session row,
            # its branch, every remapped turn and both head updates -- a
            # failure mid-clone rolls the whole clone back instead of
            # leaving a session with half its turns committed.
            with self.write_transaction():
                self._conn.execute(
                    "INSERT INTO sessions(session_id, project_root, title, mode,"
                    " active_branch, head_turn_id, created_at, updated_at,"
                    " metadata_json, folder_name, tags_json,"
                    " parent_session_id) VALUES (?, ?, ?, ?, ?, NULL, ?, ?, ?,"
                    " ?, ?, ?)",
                    (new_sid, src.project_root, new_title, src.mode,
                     _DEFAULT_BRANCH, _now(), _now(),
                     self._redact_json(dict(src.metadata)),
                     str(getattr(src, "folder_name", "") or ""),
                     json.dumps(list(getattr(src, "tags", ()) or ()),
                                ensure_ascii=False),
                     src.session_id))
                self._conn.execute(
                    "INSERT INTO branches(session_id, branch_name, head_turn_id,"
                    " parent_branch, fork_turn_id, summary, worktree_path,"
                    " worktree_branch, created_at) VALUES (?, ?, NULL, NULL, NULL,"
                    " '', '', '', ?)",
                    (new_sid, _DEFAULT_BRANCH, _now()))
                # Remap parent links to fresh turn ids so PKs never collide.
                id_map: dict[str, str] = {}
                head = None
                for t in chain:
                    new_tid = new_turn_id()
                    id_map[t.turn_id] = new_tid
                    parent = id_map.get(t.parent_turn_id) if t.parent_turn_id else None
                    head = new_tid
                    self._conn.execute(
                        "INSERT INTO turns(turn_id, session_id, branch_name,"
                        " parent_turn_id, seq, role, content, model, profile,"
                        " checkpoint_id, tokens_in, tokens_out, cost_usd, created_at,"
                        " metadata_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (new_tid, new_sid, _DEFAULT_BRANCH, parent, t.seq, t.role,
                         t.content, t.model, t.profile, t.checkpoint_id, t.tokens_in,
                         t.tokens_out, t.cost_usd, t.created_at, self._dumps(t.metadata)))
                self._conn.execute(
                    "UPDATE sessions SET head_turn_id = ? WHERE session_id = ?",
                    (head, new_sid))
                self._conn.execute(
                    "UPDATE branches SET head_turn_id = ? WHERE session_id = ?"
                    " AND branch_name = ?", (head, new_sid, _DEFAULT_BRANCH))
        return self.get_session(new_sid)  # type: ignore[return-value]

    # -- legacy checkpoint import (read-only migration adapter) -------------
    def import_legacy_checkpoint(self, *, task: str = "", reply: str = "",
                                 messages: list[dict] | None = None,
                                 mode: str = "ask", model: str = "",
                                 profile: str = "", metadata: dict | None = None
                                 ) -> SessionRecord:
        """Re-record one legacy conversation checkpoint as a store session.

        The migration path from `checkpoint.py`: a legacy
        ``.pedacito/checkpoints/*.json`` record is read (never modified) and
        re-recorded here, so `sessions`, `/tree` and resume treat it as
        first-class history. The checkpoint's task becomes the session title
        and first user turn, its stored messages become user/assistant turns,
        and the final reply a trailing assistant turn. Returns the new session.
        """
        mode = str(mode or "ask").strip().lower() or "ask"
        if mode not in SESSION_MODES:
            mode = "ask"
        title = (str(task or "").splitlines()[:1] or [""])[0][:200]
        sid = new_session_id()
        root_posix = "" if self.root is None else self.root.as_posix()
        now = _now()
        branch = self._detect_git_branch() if self.root is not None else ""
        model_s = str(model or "")
        profile_s = str(profile or "")
        # One transaction for the whole import: the session, its branch and
        # every turn commit atomically (a failure mid-import can never leave a
        # half-recorded session), instead of create + N appends.
        with self.write_transaction():
            self._create_session_tx(
                sid, root_posix, self._redact(title), mode, branch, "", now,
                self._redact_json(metadata), False)
            if str(task or "").strip():
                self._append_turn_tx(sid, "user", str(task or ""),
                                     model=model_s, profile=profile_s)
            for m in list(messages or []):
                if not isinstance(m, dict):
                    continue
                role = str(m.get("role") or "").strip().lower()
                content = m.get("content")
                if isinstance(content, list):
                    content = "\n".join(
                        str(p.get("text") or "") for p in content
                        if isinstance(p, dict))
                content = str(content or "")
                if not content or role not in _TURN_ROLES:
                    continue
                self._append_turn_tx(sid, role, content,
                                     model=model_s, profile=profile_s)
            if str(reply or "").strip():
                self._append_turn_tx(sid, "assistant", str(reply or ""),
                                     model=model_s, profile=profile_s)
        return self.get_session(sid)  # type: ignore[return-value]

    # -- lockstep rewind ---------------------------------------------------
    def rewind(self, session_id: str, target_turn_id: str, *,
               restore_files: bool = True, force: bool = False) -> RewindResult:
        sid = str(session_id or "")
        target = str(target_turn_id or "").strip()
        with self._lock:
            sess = self.get_session(sid)
            if sess is None:
                raise ValueError(f"no such session: {session_id!r}")
            turn = self.get_turn(target)
            if turn is None or turn.session_id != sid:
                raise ValueError(f"no such turn {target!r} in session {sid!r}")
            checkpoint_id = turn.checkpoint_id
            branch_name = turn.branch_name
        # Filesystem restore runs OUTSIDE self._lock (it copies many files and
        # may spawn git); the DB is only touched afterwards.
        files_restored = 0
        files_unchanged = 0
        restored_names: tuple[str, ...] = ()
        safety_id = ""
        if restore_files and checkpoint_id and self.root is not None:
            # Filesystem first: if it fails, the DB is left untouched, so
            # the transcript and the workspace never diverge.
            from . import checkpoints
            try:
                res = checkpoints.restore_checkpoint(
                    self.root, checkpoint_id, files=None)
            except _SESSION_STORE_ERRORS as exc:
                logger.debug("Could not restore rewind checkpoint %s: %s",
                             checkpoint_id, exc)
                return RewindResult(
                    ok=False, session_id=sid, branch_name=branch_name,
                    target_turn_id=target, checkpoint_id=checkpoint_id,
                    files_restored=0, files_unchanged=0,
                    detail=f"{type(exc).__name__}: {exc}")
            files_restored = len(res.get("restored") or [])
            files_unchanged = len(res.get("identical") or [])
            restored_names = tuple(
                str(name) for name in (res.get("restored") or []))
            safety_id = str(res.get("safety_id") or "")
        # One atomic DB transaction for both heads.
        try:
            with self.write_transaction():
                self._conn.execute(
                    "UPDATE branches SET head_turn_id = ? WHERE session_id = ?"
                    " AND branch_name = ?", (target, sid, branch_name))
                self._conn.execute(
                    "UPDATE sessions SET head_turn_id = ?, active_branch = ?,"
                    " updated_at = ? WHERE session_id = ?",
                    (target, branch_name, _now(), sid))
        except _SESSION_STORE_ERRORS as exc:
            logger.debug("Could not complete rewind for session %s: %s",
                         sid, exc)
            return RewindResult(
                ok=False, session_id=sid, branch_name=branch_name,
                target_turn_id=target, checkpoint_id=checkpoint_id,
                files_restored=files_restored, files_unchanged=files_unchanged,
                safety_checkpoint_id=safety_id,
                detail=f"{type(exc).__name__}: {exc}",
                restored_files=restored_names)
        return RewindResult(
            ok=True, session_id=sid, branch_name=branch_name,
            target_turn_id=target, checkpoint_id=checkpoint_id,
            files_restored=files_restored, files_unchanged=files_unchanged,
            safety_checkpoint_id=safety_id,
            restored_files=restored_names)

    # -- distillation & retention ------------------------------------------
    @staticmethod
    def _summary_clip(text: str, limit: int) -> str:
        """One collapsed line of at most `limit` chars (``…`` when cut)."""
        body = " ".join(str(text or "").split())
        if len(body) <= limit:
            return body
        cut = body[: max(0, limit - 1)].rstrip()
        return cut + "…"

    @staticmethod
    def _summary_truncate(text: str, limit: int) -> tuple[str, bool]:
        """Truncate at a line/word boundary, never above `limit` chars."""
        if len(text) <= limit:
            return text, False
        if limit <= 0:
            return "", True
        head = text[: max(0, limit - 1)]
        cut = max(head.rfind("\n"), head.rfind(" "))
        if cut >= max(0, limit // 2):
            head = head[:cut]
        head = head.rstrip()
        if len(head) >= limit:
            head = head[:limit]
        else:
            head += "…"
        return head[:limit], True

    def distill_summary(self, session_id: str, *,
                        max_chars: int = SUMMARY_DEFAULT_CHARS
                        ) -> dict[str, Any]:
        """A bounded, redacted summary/decision block for a closed session.

        Deterministic and offline: it reads only the stored session title,
        mode, git branch, branch summaries, `role == "summary"` turns, the
        first `user` goal and the final `assistant` conclusion. Bulky
        `role == "tool"` observations are never read nor copied, so importing
        a session cannot blow the prompt budget or the KV-cache prefix.
        """
        sid = str(session_id or "").strip()
        try:
            limit = int(max_chars)
        except (TypeError, ValueError):
            limit = SUMMARY_DEFAULT_CHARS
        limit = max(0, min(limit, SUMMARY_HARD_MAX_CHARS))
        sess = self.get_session(sid)
        if sess is None:
            return {"ok": False, "session_id": sid, "error": "no such session"}
        # `role = 'tool'` is filtered in SQL: a huge raw observation is never
        # loaded into memory, let alone returned to a model.
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM turns WHERE session_id = ? AND role != 'tool'"
                " ORDER BY seq ASC, rowid ASC",
                (sess.session_id,)).fetchall()
        turns = [t for t in (self._turn_from_row(r) for r in rows)
                 if t is not None]
        first_user = next(
            (t for t in turns if t.role == "user" and t.content.strip()), None)
        final_assistant = next(
            (t for t in reversed(turns)
             if t.role == "assistant" and t.content.strip()), None)
        summary_turns = [t for t in turns
                         if t.role == "summary" and t.content.strip()]
        branches = [b for b in self.list_branches(sess.session_id)
                    if b.summary.strip()]

        lines: list[str] = [f"Session: {sess.title or '(untitled)'}",
                            f"Mode: {sess.mode}"]
        if sess.git_branch:
            lines.append(f"Git branch: {sess.git_branch}")
        if first_user is not None:
            lines += ["", "Goal:",
                      self._summary_clip(first_user.content, 500)]
        if branches:
            lines += ["", "Branch summaries:"]
            for b in branches[:6]:
                lines.append(
                    f"- {b.branch_name}: {self._summary_clip(b.summary, 300)}")
        if summary_turns:
            lines += ["", "Recorded summaries:"]
            for t in summary_turns[:8]:
                lines.append(f"- {self._summary_clip(t.content, 500)}")
        if final_assistant is not None:
            lines += ["", "Conclusion / decisions:",
                      self._summary_clip(final_assistant.content, 1200)]

        text = self._redact_always("\n".join(lines).strip(),
                                   redact_paths=True)
        text, truncated = self._summary_truncate(text, limit)
        return {
            "ok": True,
            "session_id": sess.session_id,
            "title": self._redact_always(sess.title, redact_paths=True),
            "mode": sess.mode,
            "git_branch": self._redact_always(sess.git_branch,
                                              redact_paths=True),
            "summary": text,
            "char_count": len(text),
            "truncated": truncated,
        }

    # -- compaction archives (SCHEMA_VERSION 3) -----------------------------
    def archive_compaction_segment(
        self,
        session_id: str,
        *,
        branch_name: str = "",
        regime: str = "eocc",
        pre_turn_id: str = "",
        tokens_before: int = 0,
        tokens_after: int = 0,
        prefix_hash: str = "",
        archived_messages: list[dict] | None = None,
        handoff_brief: str = "",
        root_task: Any = None,
    ) -> CompactionArchive:
        """Durably archive the messages replaced by an EoCC/SAC compaction, so
        `/rewind` and `/tree` can restore the pre-compaction lineage losslessly.

        `archived_messages` is stored redacted; the archived segment never
        affects the live turn lineage (`turns`), only the archive table.
        """
        sid = str(session_id or "").strip()
        if not sid:
            raise ValueError("session_id is required")
        branch = str(branch_name or "").strip() or _DEFAULT_BRANCH
        regime = str(regime or "eocc").strip().lower() or "eocc"
        messages = archived_messages if isinstance(archived_messages, list) else []
        payload = json.dumps(self._redact_data(list(messages)),
                             ensure_ascii=False)
        root_task_data: dict[str, Any] = {}
        if root_task is not None:
            root_task_data = RootTaskRecord.from_dict(root_task).to_dict()
        else:
            existing_rt = self._read_root_task_row(sid)
            if existing_rt is not None:
                root_task_data = RootTaskRecord.from_dict(existing_rt).to_dict()
        root_task_json = self._redact_json(root_task_data)
        archive_id = _new_id("cmp")
        now = _now()
        with self.write_transaction():
            self._conn.execute(
                "INSERT INTO compaction_archives"
                "(archive_id, session_id, branch_name, regime, pre_turn_id,"
                " tokens_before, tokens_after, prefix_hash,"
                " archived_messages_json, handoff_brief, created_at,"
                " root_task_json)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (archive_id, sid, branch, regime, str(pre_turn_id or ""),
                 int(tokens_before or 0), int(tokens_after or 0),
                 str(prefix_hash or ""), payload,
                 self._redact(str(handoff_brief or "")), now,
                 root_task_json))
        return self.get_compaction_archive(archive_id)  # type: ignore[return-value]

    def get_compaction_archive(self, archive_id: str) -> CompactionArchive | None:
        aid = str(archive_id or "").strip()
        if not aid or self._missing:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM compaction_archives WHERE archive_id = ?",
                (aid,)).fetchone()
            return self._archive_from_row(row)

    @staticmethod
    def _archive_from_row(row: sqlite3.Row | None) -> CompactionArchive | None:
        if row is None:
            return None
        root_task: dict[str, Any] = {}
        try:
            keys = set(row.keys())
        except AttributeError:
            keys = set()
        if "root_task_json" in keys:
            root_task = SessionStore._loads(row["root_task_json"])
        return CompactionArchive(
            archive_id=str(row["archive_id"]),
            session_id=str(row["session_id"]),
            branch_name=str(row["branch_name"]),
            regime=str(row["regime"]),
            pre_turn_id=str(row["pre_turn_id"]) if row["pre_turn_id"] else "",
            tokens_before=int(row["tokens_before"] or 0),
            tokens_after=int(row["tokens_after"] or 0),
            prefix_hash=str(row["prefix_hash"] or ""),
            archived_messages_json=str(row["archived_messages_json"]),
            handoff_brief=str(row["handoff_brief"]),
            created_at=float(row["created_at"]),
            root_task=root_task,
        )

    def list_compaction_archives(self, session_id: str,
                                 branch_name: str | None = None
                                 ) -> list[CompactionArchive]:
        """Archived pre-compaction segments for a session (oldest first)."""
        sid = str(session_id or "").strip()
        if not sid or self._missing:
            return []
        with self._lock:
            if branch_name:
                rows = self._conn.execute(
                    "SELECT * FROM compaction_archives"
                    " WHERE session_id = ? AND branch_name = ?"
                    " ORDER BY created_at ASC, rowid ASC",
                    (sid, str(branch_name))).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM compaction_archives WHERE session_id = ?"
                    " ORDER BY created_at ASC, rowid ASC", (sid,)).fetchall()
        return [a for a in (self._archive_from_row(r) for r in rows) if a is not None]

    def count_compaction_archives(self, session_id: str,
                                  branch_name: str | None = None) -> int:
        """Number of archived compaction segments (surfaced by `/tree`).

        WP-9004: a ``SELECT COUNT(*)`` -- the old ``len(list_...)`` materialised
        every archived message JSON just to count rows."""
        sid = str(session_id or "").strip()
        if not sid or self._missing:
            return 0
        with self._lock:
            if branch_name:
                row = self._conn.execute(
                    "SELECT COUNT(*) FROM compaction_archives"
                    " WHERE session_id = ? AND branch_name = ?",
                    (sid, str(branch_name))).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT COUNT(*) FROM compaction_archives"
                    " WHERE session_id = ?", (sid,)).fetchone()
        return int(row[0])

    def restore_root_task_from_archive(
        self, archive_id: str, *, session_id: str = ""
    ) -> RootTaskRecord | None:
        """Rehydrate a root-task snapshot archived with a compaction segment."""
        archive = self.get_compaction_archive(archive_id)
        if archive is None or not archive.root_task:
            return None
        record = RootTaskRecord.from_dict(archive.root_task)
        target_sid = str(session_id or archive.session_id or "").strip()
        if target_sid and self.get_session(target_sid) is not None:
            record = self.save_root_task(target_sid, record)
        return record

    def delete_session(self, session_id: str) -> bool:
        """Delete a session and everything that belongs to it, atomically.

        Turns and branches cascade through their foreign keys; the
        ``compaction_archives`` table has no FK (it predates them), so its
        rows are removed explicitly in the SAME transaction -- a deleted
        session never leaves archived pre-compaction messages behind.
        Returns True when a session was deleted, False when none matched.
        """
        sid = str(session_id or "").strip()
        if not sid:
            return False
        with self._lock:
            with self.write_transaction():
                cur = self._conn.execute(
                    "DELETE FROM sessions WHERE session_id = ?", (sid,))
                deleted = bool(cur.rowcount)
                self._conn.execute(
                    "DELETE FROM compaction_archives WHERE session_id = ?",
                    (sid,))
        return deleted

    def gc(self, *, auto_archive_days: int = 30,
           tool_output_gc_days: int = 14,
           scratch_max_age_days: int = 7,
           tool_output_max_chars: int = 400,
           dry_run: bool = False,
           now: float | None = None) -> GcReport:
        """Archive stale sessions, compact old tool output, prune scratch logs.

        - Unpinned, non-archived sessions with ``updated_at`` older than
          `auto_archive_days` are archived (a pinned session is never touched).
        - Old `role == "tool"` turns longer than `tool_output_max_chars` are
          replaced with a short receipt. `summary`, `user` and `assistant`
          turns are never modified; `preserved_summaries` counts the
          `role == "summary"` turns left fully intact by this pass.
        - `.pedacito/scratch/*.log` files older than `scratch_max_age_days`
          are removed, skipping symlinks/junctions and verifying that each
          resolved path stays inside the scratch directory.
        - Orphaned `compaction_archives` rows (whose session no longer
          exists) are purged; `orphan_archives_purged` counts them.

        `dry_run=True` performs no DB or filesystem mutation but reports the
        exact counts an apply pass would produce. A value <= 0 disables a rule.
        """

        def _days(value: Any) -> float:
            try:
                return max(0.0, float(value or 0))
            except (TypeError, ValueError):
                return 0.0

        now_ts = float(now) if now is not None else _now()
        archive_days = _days(auto_archive_days)
        tool_days = _days(tool_output_gc_days)
        scratch_days = _days(scratch_max_age_days)
        try:
            max_chars = max(1, int(tool_output_max_chars))
        except (TypeError, ValueError):
            max_chars = 400

        archived_ids: list[str] = []
        tool_pruned = 0
        tool_freed = 0
        preserved_summaries = 0

        if self._missing:
            # A read-only open of a repo with no sessions.db: nothing to GC.
            return GcReport(dry_run=bool(dry_run), sessions_archived=0,
                            tool_turns_pruned=0, tool_bytes_freed=0,
                            scratch_files_removed=0, scratch_bytes_freed=0)

        with self._lock:
            # Read phase: decide what to archive/prune/purge without writing.
            if archive_days > 0:
                cutoff = now_ts - archive_days * 86400
                rows = self._conn.execute(
                    "SELECT session_id FROM sessions"
                    " WHERE pinned = 0 AND archived = 0 AND updated_at < ?"
                    " ORDER BY updated_at ASC, session_id ASC",
                    (cutoff,)).fetchall()
                archived_ids = [str(r["session_id"]) for r in rows]

            tool_rows: list[tuple[str, str]] = []
            if tool_days > 0:
                cutoff = now_ts - tool_days * 86400
                rows = self._conn.execute(
                    "SELECT turn_id, content FROM turns"
                    " WHERE role = 'tool' AND created_at < ?"
                    " AND length(content) > ?"
                    " ORDER BY created_at ASC, turn_id ASC",
                    (cutoff, max_chars)).fetchall()
                for row in rows:
                    content = str(row["content"] or "")
                    receipt = (f"[pruned tool output: {len(content)} chars"
                               " removed by sessions gc]")
                    tool_pruned += 1
                    tool_freed += max(
                        0,
                        len(content.encode("utf-8"))
                        - len(receipt.encode("utf-8")))
                    tool_rows.append((str(row["turn_id"]), receipt))
                preserved_summaries = int(self._conn.execute(
                    "SELECT COUNT(*) FROM turns WHERE role = 'summary'"
                ).fetchone()[0])

            # WP-9004: compaction_archives has no FK to sessions, so a
            # deleted session can leave archived pre-compaction messages
            # behind. Purge those orphans (a dry run only counts them).
            orphan_archives = int(self._conn.execute(
                "SELECT COUNT(*) FROM compaction_archives"
                " WHERE session_id NOT IN (SELECT session_id FROM sessions)"
            ).fetchone()[0])

            if dry_run:
                # No commit: a dry run must leave the database byte-identical.
                pass
            else:
                # One BEGIN IMMEDIATE transaction for every write (archive,
                # prune, purge) so the pass commits atomically.
                with self.write_transaction():
                    if archived_ids:
                        self._conn.executemany(
                            "UPDATE sessions SET archived = 1"
                            " WHERE session_id = ?",
                            [(sid,) for sid in archived_ids])
                    for tid, receipt in tool_rows:
                        self._conn.execute(
                            "UPDATE turns SET content = ? WHERE turn_id = ?",
                            (receipt, tid))
                    if orphan_archives:
                        self._conn.execute(
                            "DELETE FROM compaction_archives"
                            " WHERE session_id NOT IN"
                            " (SELECT session_id FROM sessions)")
                try:
                    self._conn.execute("PRAGMA optimize")
                except sqlite3.OperationalError:
                    pass

        scratch_files = 0
        scratch_freed = 0
        if scratch_days > 0 and self.root is not None:
            from . import security
            dot_dir = self.root / ".pedacito"
            scratch_dir = dot_dir / "scratch"
            try:
                scratch_real = scratch_dir.resolve()
            except OSError:
                scratch_real = None
            if (scratch_real is not None and scratch_dir.is_dir()
                    and not dot_dir.is_symlink()
                    and not security.is_junction_or_reparse(dot_dir)
                    and not scratch_dir.is_symlink()
                    and not security.is_junction_or_reparse(scratch_dir)
                    and scratch_real.is_relative_to(self.root)):
                cutoff = now_ts - scratch_days * 86400
                try:
                    candidates = sorted(scratch_dir.glob("*.log"))
                except OSError:
                    candidates = []
                for path in candidates:
                    try:
                        # Never follow a symlink or NTFS junction out of the
                        # project: a link named `x.log` could point at a
                        # secret file that must not be deleted.
                        if path.is_symlink() \
                                or security.is_junction_or_reparse(path):
                            continue
                        resolved = path.resolve()
                        if not resolved.is_relative_to(scratch_real):
                            continue
                        st = resolved.stat()
                    except OSError:
                        continue
                    if st.st_mtime >= cutoff:
                        continue
                    if not dry_run:
                        try:
                            resolved.unlink()
                        except OSError:
                            continue
                    scratch_files += 1
                    scratch_freed += int(st.st_size)

        return GcReport(
            dry_run=bool(dry_run),
            sessions_archived=len(archived_ids),
            tool_turns_pruned=tool_pruned,
            tool_bytes_freed=tool_freed,
            scratch_files_removed=scratch_files,
            scratch_bytes_freed=scratch_freed,
            archived_session_ids=tuple(archived_ids),
            preserved_summaries=preserved_summaries,
            orphan_archives_purged=orphan_archives,
        )

    # -- handoff & export --------------------------------------------------
    def handoff_payload(self, session_id: str, *, target_mode: str = "task",
                        max_chars: int = 6000) -> dict[str, Any]:
        sid = str(session_id or "")
        sess = self.get_session(sid)
        if sess is None:
            return {"session_id": sid, "ok": False, "error": "no such session"}
        chain = self.lineage(sid)
        parts: list[str] = []
        turns: list[dict[str, Any]] = []
        total = 0
        for t in chain:
            role = t.role
            body = t.content
            turns.append({
                "role": role, "content": body, "model": t.model,
                "profile": t.profile, "checkpoint_id": t.checkpoint_id,
                "turn_id": t.turn_id,
            })
            if role in ("system", "summary"):
                line = body
            else:
                line = f"[{role}] {body}"
            parts.append(line)
            total += len(line)
        text = "\n\n".join(parts)
        truncated = len(text) > int(max_chars or 6000)
        if truncated:
            text = text[: int(max_chars or 6000)]
        return {
            "session_id": sid,
            "ok": True,
            "title": sess.title,
            "mode": sess.mode,
            "target_mode": target_mode,
            "branch": sess.active_branch,
            "prompt": text,
            "turns": turns,
            "char_count": len(text),
            "truncated": truncated,
        }

    def export_jsonl(self, session_id: str, out_path: Path | None = None) -> Path:
        sid = str(session_id or "")
        sess = self.get_session(sid)
        if sess is None:
            raise ValueError(f"no such session: {session_id!r}")
        turns = self._all_turns(sid)
        if out_path is None:
            if self.root is None:
                from . import instance_paths
                base = instance_paths.user_state_dir() / GLOBAL_SESSIONS_SUBDIR
            else:
                base = state_dir(self.root, "sessions")
            base.mkdir(parents=True, exist_ok=True)
            out = base / f"{sid}.jsonl"
        else:
            out = Path(out_path)
            if self.root is not None:
                from . import security
                out = security.resolve_safe_path(self.root, str(out))
            out.parent.mkdir(parents=True, exist_ok=True)
        from . import safety as safety_mod

        def _export_clean(value):
            if isinstance(value, str):
                return safety_mod.redact_for_export(value)
            if isinstance(value, dict):
                return {_export_clean(str(k)): _export_clean(v)
                        for k, v in value.items()}
            if isinstance(value, (list, tuple)):
                return [_export_clean(v) for v in value]
            return value

        lines = []
        for t in turns:
            rec = {
                "turn_id": t.turn_id, "session_id": t.session_id,
                "branch_name": t.branch_name, "parent_turn_id": t.parent_turn_id,
                "seq": t.seq, "role": t.role,
                "content": _export_clean(t.content),
                "model": _export_clean(t.model),
                "profile": _export_clean(t.profile),
                "checkpoint_id": t.checkpoint_id, "tokens_in": t.tokens_in,
                "tokens_out": t.tokens_out, "cost_usd": t.cost_usd,
                "created_at": t.created_at,
                "metadata": _export_clean(t.metadata),
            }
            lines.append(json.dumps(rec, ensure_ascii=False))
        from . import fileio
        fileio.write(out, "\n".join(lines) + ("\n" if lines else ""))
        return out

    def search_turns(self, query: str, *, limit: int = 20) -> list[TurnNode]:
        q = str(query or "").strip()
        if not q or self._missing:
            return []
        limit = max(1, int(limit or 20))
        needle = "%" + q.replace("\\", "\\\\").replace("%", "\\%") \
                    .replace("_", "\\_") + "%"
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM turns WHERE content LIKE ? ESCAPE '\\'"
                " ORDER BY created_at DESC, rowid DESC LIMIT ?", (needle, limit)).fetchall()
        return [t for t in (self._turn_from_row(r) for r in rows) if t is not None]

    # -- misc helpers ------------------------------------------------------
    @staticmethod
    def _safe_branch_name(name: str) -> str:
        text = str(name or "").strip()
        return "".join(c if c.isalnum() or c in "-_." else "-" for c in text)


def _rec_get(record: Any, name: str, default: Any = None) -> Any:
    if isinstance(record, dict):
        return record.get(name, default)
    return getattr(record, name, default)


def _status_group_key(record: Any) -> str:
    archived = bool(_rec_get(record, "archived", False))
    pinned = bool(_rec_get(record, "pinned", False))
    badge = str(_rec_get(record, "status_badge", "") or "").strip().lower()
    wt_status = str(_rec_get(record, "worktree_status", "") or "").strip().lower()
    meta = _rec_get(record, "metadata", {}) or {}
    status = ""
    if isinstance(meta, dict):
        status = str(meta.get("last_status") or meta.get("status") or "").strip().lower()
    attention_statuses = {
        "needs_attention", "attention", "failed", "fail", "error", "blocked",
        "waiting_permission", "waiting_review", "waiting_subagent", "paused",
        "paused_rate_limit", "cancelled", "canceled", "stopped", "timeout",
    }
    benign_badges = {
        "", "ok", "none", "normal", "active", "running", "done", "idle",
    }
    badge_attention = bool(badge) and badge not in benign_badges
    needs_attention = (
        badge_attention
        or status in attention_statuses
        or wt_status in {"dirty", "missing", "error", "stale", "failed", "blocked"}
    )
    if archived:
        return "archived"
    if pinned:
        return "pinned"
    if needs_attention:
        return "needs_attention"
    return "active"


def group_sessions(records: Any, group_by: str = "folder") -> list[dict]:
    """Group session records for organized listing.

    Returns ``[{key, label, sessions}, ...]``. Supported ``group_by`` values:
    ``folder``, ``project``, ``status`` and ``tag``. Status groups are ordered
    ``Pinned``, ``Needs Attention``, ``Active``, ``Archived`` with archived
    last and pinned first; every session appears in exactly one status group.
    """
    items = list(records or ())
    mode = str(group_by or "folder").strip().lower() or "folder"
    if mode not in ("folder", "project", "status", "tag"):
        mode = "folder"
    if mode == "status":
        specs = (
            ("pinned", "Pinned"),
            ("needs_attention", "Needs Attention"),
            ("active", "Active"),
            ("archived", "Archived"),
        )
        buckets: dict[str, list[Any]] = {key: [] for key, _label in specs}
        for rec in items:
            buckets[_status_group_key(rec)].append(rec)
        return [
            {"key": key, "label": label, "sessions": buckets[key]}
            for key, label in specs if buckets[key]
        ]
    if mode == "project":
        buckets_map: dict[str, list[Any]] = {}
        for rec in items:
            root = str(_rec_get(rec, "project_root", "") or "")
            buckets_map.setdefault(root, []).append(rec)
        groups = []
        for key in sorted(buckets_map, key=lambda k: (k == "", k.casefold())):
            label = Path(key).name if key else "Global"
            if key and not label:
                label = key
            groups.append({"key": key, "label": label,
                           "sessions": buckets_map[key]})
        return groups
    if mode == "tag":
        buckets_map = {}
        for rec in items:
            raw_tags = _rec_get(rec, "tags", ()) or ()
            if isinstance(raw_tags, str):
                raw_tags = [raw_tags]
            tags = []
            for tag in raw_tags:
                text = str(tag or "").strip()
                if text and text not in tags:
                    tags.append(text)
            if not tags:
                buckets_map.setdefault("", []).append(rec)
            else:
                for tag in tags:
                    buckets_map.setdefault(tag, []).append(rec)
        groups = []
        for key in sorted(buckets_map, key=lambda k: (k == "", k.casefold())):
            label = key if key else "Untagged"
            groups.append({"key": key, "label": label,
                           "sessions": buckets_map[key]})
        return groups
    # folder
    buckets_map = {}
    for rec in items:
        folder = str(_rec_get(rec, "folder_name",
                             _rec_get(rec, "folder", "")) or "").strip()
        buckets_map.setdefault(folder, []).append(rec)
    groups = []
    for key in sorted(buckets_map, key=lambda k: (k == "", k.casefold())):
        label = key if key else "Unfiled"
        groups.append({"key": key, "label": label,
                       "sessions": buckets_map[key]})
    return groups


def _path_size(path: Path) -> int:
    total = 0
    try:
        if path.is_symlink() or path.is_file():
            return int(path.lstat().st_size) if path.is_file() else 0
        for base, dirs, files in os.walk(path, followlinks=False):
            base_p = Path(base)
            for name in files:
                fp = base_p / name
                try:
                    if fp.is_symlink():
                        continue
                    total += int(fp.lstat().st_size)
                except OSError:
                    continue
            dirs[:] = [d for d in dirs
                       if not (base_p / d).is_symlink()]
    except OSError:
        return total
    return total


def _worktree_has_live_owner(child: Path) -> bool:
    try:
        state_root = child / ".pedacito" / "sessions_state"
        if not state_root.is_dir():
            return False
        from . import worktree as wt
        for owner_file in state_root.glob("*/owner.pid"):
            try:
                data = json.loads(owner_file.read_text(encoding="utf-8"))
                pid = int(data.get("pid") or 0)
            except (OSError, ValueError, TypeError, AttributeError):
                continue
            if pid > 0 and wt.is_pid_alive(pid):
                return True
    except (OSError, ImportError):
        return False
    return False


def _worktree_dirty(child: Path) -> bool:
    try:
        from . import worktree as wt
        return bool(wt.is_dirty(child))
    except Exception:
        pass
    try:
        import subprocess
        proc = subprocess.run(
            ["git", "-C", str(child), "status", "--porcelain"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=15, check=False)
        if proc.returncode == 0:
            return bool(proc.stdout.strip())
    except Exception:
        pass
    return False


def hygiene_cleanup(root: Path | str | None, *, dry_run: bool = True,
                    session_ids: Any = None,
                    scratch_max_age_days: int = 7) -> dict[str, Any]:
    """Safely clean stale `.pedacito/` scratch artifacts and orphan worktrees.

    Dry by default: ``dry_run=True`` performs no filesystem or DB writes and
    reports the exact work an apply pass would do. Dirty, active/owned or
    session-linked worktrees are never touched; symlinks/junctions are skipped;
    all paths stay confined to ``<root>/.pedacito``.
    """
    report: dict[str, Any] = {
        "dry_run": bool(dry_run),
        "worktrees_removed": 0,
        "worktrees_kept": 0,
        "artifacts_removed": 0,
        "bytes_freed": 0,
        "candidates": [],
    }
    root_path = _resolved(root)
    if root_path is None:
        return report
    try:
        from . import security
    except ImportError:
        security = None  # type: ignore[assignment]
    dot_dir = root_path / ".pedacito"
    try:
        if not dot_dir.exists():
            return report
        if (dot_dir.is_symlink()
                or (security is not None
                    and security.is_junction_or_reparse(dot_dir))):
            return report
        dot_real = dot_dir.resolve()
        if not dot_real.is_relative_to(root_path):
            return report
    except OSError:
        return report

    # Resolve protected/linked worktree paths from the project's store
    # (read-only open: never creates `.pedacito/` or mutates the DB).
    linked_paths: set[str] = set()
    explicit_ids: set[str] = set()
    if session_ids is not None:
        if isinstance(session_ids, str):
            session_ids = [session_ids]
        try:
            explicit_ids = {str(v).strip() for v in session_ids
                            if str(v).strip()}
        except TypeError:
            explicit_ids = set()
    db_path = state_dir(root_path, DB_NAME)
    if db_path.exists():
        sidecars = [Path(str(db_path) + s) for s in ("-wal", "-shm")]
        sidecars_existed = {p: p.exists() for p in sidecars}
        try:
            with SessionStore(root_path, read_only=True) as store:
                if not store.missing:
                    with store._lock:
                        if store._has_session_column("worktree_path"):
                            rows = store._conn.execute(
                                "SELECT session_id, worktree_path FROM sessions"
                                " WHERE worktree_path <> ''").fetchall()
                            for row in rows:
                                wp = str(row["worktree_path"] or "").strip()
                                if not wp:
                                    continue
                                safe_wp = _resolved(wp)
                                if safe_wp is not None:
                                    linked_paths.add(safe_wp.as_posix())
                        try:
                            brows = store._conn.execute(
                                "SELECT worktree_path FROM branches"
                                " WHERE worktree_path <> ''").fetchall()
                            for row in brows:
                                wp = str(row["worktree_path"] or "").strip()
                                if wp:
                                    safe_wp = _resolved(wp)
                                    if safe_wp is not None:
                                        linked_paths.add(safe_wp.as_posix())
                        except sqlite3.Error:
                            pass
                    if explicit_ids:
                        for sid in explicit_ids:
                            rec = store.get_session(sid)
                            if rec is not None and getattr(rec, "worktree_path", ""):
                                wp = _resolved(rec.worktree_path)
                                if wp is not None:
                                    linked_paths.add(wp.as_posix())
        except Exception:
            pass
        finally:
            # A read-only SQLite connection may create empty -wal/-shm
            # sidecars; remove ones we created so a dry run mutates nothing.
            for path in sidecars:
                if sidecars_existed.get(path):
                    continue
                try:
                    if path.exists():
                        path.unlink()
                except OSError:
                    pass

    now_ts = _now()
    # --- stale scratch artifacts (.log/.tmp/.lock) -----------------------
    try:
        days = max(0.0, float(scratch_max_age_days or 0))
    except (TypeError, ValueError):
        days = 0.0
    scratch_dir = dot_dir / "scratch"
    try:
        scratch_ok = (
            days > 0 and scratch_dir.exists()
            and not scratch_dir.is_symlink()
            and not (security is not None
                     and security.is_junction_or_reparse(scratch_dir))
        )
        if scratch_ok:
            scratch_real = scratch_dir.resolve()
            scratch_ok = (scratch_real.is_relative_to(dot_real)
                          and scratch_real.is_relative_to(root_path))
    except OSError:
        scratch_ok = False
    if scratch_ok:
        cutoff = now_ts - days * 86400
        seen_artifacts: set[str] = set()
        for pattern in ("*.log", "*.tmp", "*.lock"):
            try:
                matched = sorted(scratch_dir.glob(pattern))
            except OSError:
                matched = []
            for path in matched:
                key = str(path)
                if key in seen_artifacts:
                    continue
                seen_artifacts.add(key)
                try:
                    if (path.is_symlink()
                            or (security is not None
                                and security.is_junction_or_reparse(path))):
                        continue
                    resolved = path.resolve()
                    if (not resolved.is_relative_to(scratch_real)
                            or not resolved.is_file()):
                        continue
                    st = resolved.stat()
                except OSError:
                    continue
                if st.st_mtime >= cutoff:
                    continue
                size = int(st.st_size)
                removed = True
                if not dry_run:
                    try:
                        resolved.unlink()
                    except OSError:
                        removed = False
                if not removed:
                    continue
                report["artifacts_removed"] += 1
                report["bytes_freed"] += size
                report["candidates"].append({
                    "kind": "artifact",
                    "path": str(resolved),
                    "action": "remove",
                    "reason": "stale_scratch",
                    "bytes": size,
                })

    # --- orphaned .pedacito/worktrees/* ----------------------------------
    wt_dir = dot_dir / "worktrees"
    try:
        wt_ok = (
            wt_dir.exists() and not wt_dir.is_symlink()
            and not (security is not None
                     and security.is_junction_or_reparse(wt_dir))
        )
        if wt_ok:
            wt_real = wt_dir.resolve()
            wt_ok = (wt_real.is_relative_to(dot_real)
                     and wt_real.is_relative_to(root_path))
    except OSError:
        wt_ok = False
    if wt_ok:
        try:
            children = sorted(wt_dir.iterdir())
        except OSError:
            children = []
        for child in children:
            try:
                unsafe = (
                    child.is_symlink()
                    or (security is not None
                        and security.is_junction_or_reparse(child))
                )
                if unsafe:
                    report["worktrees_kept"] += 1
                    report["candidates"].append({
                        "kind": "worktree",
                        "path": str(child),
                        "action": "keep",
                        "reason": "symlink_or_junction",
                        "bytes": 0,
                    })
                    continue
                if not child.is_dir():
                    continue
                resolved_child = child.resolve()
                if (resolved_child.parent != wt_real
                        or not resolved_child.is_relative_to(dot_real)
                        or not resolved_child.is_relative_to(root_path)):
                    report["worktrees_kept"] += 1
                    report["candidates"].append({
                        "kind": "worktree",
                        "path": str(child),
                        "action": "keep",
                        "reason": "outside_pedacito",
                        "bytes": 0,
                    })
                    continue
            except OSError:
                continue
            reason = ""
            if resolved_child.as_posix() in linked_paths:
                reason = "linked_session"
            elif _worktree_dirty(resolved_child):
                reason = "dirty"
            elif _worktree_has_live_owner(resolved_child):
                reason = "active_owner"
            if reason:
                report["worktrees_kept"] += 1
                report["candidates"].append({
                    "kind": "worktree",
                    "path": str(resolved_child),
                    "action": "keep",
                    "reason": reason,
                    "bytes": _path_size(resolved_child),
                })
                continue
            size = _path_size(resolved_child)
            removed = True
            if not dry_run:
                try:
                    shutil.rmtree(resolved_child)
                except OSError:
                    removed = False
            if not removed:
                report["worktrees_kept"] += 1
                report["candidates"].append({
                    "kind": "worktree",
                    "path": str(resolved_child),
                    "action": "keep",
                    "reason": "remove_failed",
                    "bytes": size,
                })
                continue
            report["worktrees_removed"] += 1
            report["bytes_freed"] += size
            report["candidates"].append({
                "kind": "worktree",
                "path": str(resolved_child),
                "action": "remove",
                "reason": "orphaned",
                "bytes": size,
            })
    return report


def _resolved(root: Path | str | None) -> Path | None:
    if root is None:
        return None
    try:
        return Path(root).resolve()
    except (OSError, ValueError):
        return Path(root)


def _gui_recent_roots() -> list[Path]:
    """Project roots recorded in the GUI's ``gui_recent.json`` (best-effort)."""
    try:
        recent_file = config_mod.USER_CONFIG.parent / "gui_recent.json"
        data = json.loads(recent_file.read_text(encoding="utf-8",
                                                errors="replace"))
        if not isinstance(data, list):
            return []
        roots: list[Path] = []
        for entry in data:
            if isinstance(entry, str) and entry.strip():
                roots.append(Path(entry.strip()))
        return roots
    except (OSError, ValueError):
        return []


def discover_stores(root: Path | str | None, *,
                    scope: str = "repo") -> list[Path | None]:
    """Project roots (or ``None`` for the global store) to query.

    - ``"repo"``: ``[resolved_root]`` (or ``[None]`` when ``root`` is None).
    - ``"worktrees"``: the main repo root plus its ``.pedacito/worktrees/*``
      directories.
    - ``"all"``: the current repo, its worktrees, ``gui_recent.json`` projects,
      and the global store (``None``). Deduplicated by resolved path."""
    scope = str(scope or "repo").strip().lower()
    if scope not in ("repo", "worktrees", "all"):
        scope = "repo"
    if scope == "repo":
        return [_resolved(root)]

    results: list[Path | None] = []
    seen: set[str] = set()

    def add(path: Path | None) -> None:
        if path is None:
            if None not in results:
                results.append(None)
            return
        rp = _resolved(path)
        if rp is None:
            if None not in results:
                results.append(None)
            return
        key = rp.as_posix() if rp is not None else ""
        if key and key not in seen:
            seen.add(key)
            results.append(rp)

    if root is not None:
        add(root)
        # Worktrees recorded under the main repo's .pedacito/worktrees/.
        try:
            main = _resolved(root)
            if main is not None:
                wt_dir = main / ".pedacito" / "worktrees"
                if wt_dir.is_dir():
                    for child in sorted(wt_dir.iterdir()):
                        if child.is_dir():
                            add(child)
        except OSError:
            pass

    if scope == "all":
        for recent in _gui_recent_roots():
            add(recent)
        add(None)  # global store

    return results


# WP-9316 (Slice 16B): module-level convenience wrappers for the
# checkpoint-linked branch / attempt comparison APIs.
def compare_attempts(store: SessionStore, session_id: str,
                     attempt_a: Any, attempt_b: Any) -> dict[str, Any]:
    return store.compare_attempts(session_id, attempt_a, attempt_b)


def compare_branches(store: SessionStore, session_id: str,
                     branch_a: Any, branch_b: Any) -> dict[str, Any]:
    return store.compare_attempts(session_id, branch_a, branch_b)
