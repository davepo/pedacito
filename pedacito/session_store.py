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

import json
import logging
import re
import sqlite3
import time
import unicodedata
import uuid
from dataclasses import dataclass, field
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
SCHEMA_VERSION = 3
# WP-8102: `PRAGMA user_version` marker, stamped on open so a reopened DB can
# be told apart from a pre-FTS5 one independently of the table layout
# (`schema_meta.schema_version`).
USER_VERSION = 2

# `distill_summary()` never returns more than this many characters, whatever
# a caller asks for (the moat: a pinned summary must stay small).
SUMMARY_HARD_MAX_CHARS = 4000
SUMMARY_DEFAULT_CHARS = 2400

_DEFAULT_BRANCH = "main"

# The `mode` values a session may carry (`sessions.mode`).
SESSION_MODES = ("ask", "chat", "tui", "gui", "acp", "auto", "goal",
                 "scratchpad", "task")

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


def clean_session_title(text: str, max_len: int = 48) -> str:
    """Collapse whitespace, strip common prompt boilerplate / goal wrappers,
    and cleanly truncate at a word boundary with ``…`` to ``<= max_len`` chars.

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
    head = s[:budget]
    if len(s) > budget and not s[budget].isspace():
        cut = head.rfind(" ")
        if cut >= max(1, budget // 2):
            head = head[:cut]
    head = head.rstrip(" ,;:-/\\|·")
    if not head:
        head = s[:budget].rstrip()
    return head[:budget] + "…"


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
    metadata_json TEXT NOT NULL DEFAULT '{}'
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
    created_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_compaction_archives_session
    ON compaction_archives(session_id, branch_name);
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
            db_path = config_mod.USER_STATE_DIR / GLOBAL_SESSIONS_SUBDIR / DB_NAME
        else:
            self.root = Path(root).resolve()
            db_path = state_dir(self.root, DB_NAME)
        # WP-9004: shared connection hygiene (busy_timeout BEFORE the WAL
        # switch, foreign_keys, secure_delete) via SQLiteStore.
        super().__init__(db_path, read_only=read_only)
        self._fts5_enabled = True
        if self._read_only:
            # A read-only open runs NO DDL, NO migrations, NO FTS backfill and
            # NO file creation. When the database does not exist at all the
            # store reads as empty (`self.missing`, `self._conn is None`), so
            # `sessions list --all` / search never create an empty
            # `.pedacito/sessions.db` across unrelated repos.
            if self._missing:
                self._fts5_enabled = False
                return
            self._detect_fts_read_only()
            return
        with self._lock:
            self._conn.executescript(_SCHEMA_SQL)
            prev = self._conn.execute(
                "SELECT value FROM schema_meta WHERE key = 'schema_version'"
            ).fetchone()
            try:
                prev_version = int(prev[0]) if prev else 0
            except (TypeError, ValueError):
                prev_version = 0
            self._migrate(prev_version)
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
        for name, decl in (
            ("pinned", "INTEGER NOT NULL DEFAULT 0"),
            ("archived", "INTEGER NOT NULL DEFAULT 0"),
            ("git_branch", "TEXT NOT NULL DEFAULT ''"),
            ("pr_url", "TEXT NOT NULL DEFAULT ''"),
        ):
            if name not in cols:
                self._conn.execute(
                    f"ALTER TABLE sessions ADD COLUMN {name} {decl}")
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_sessions_pinned_updated"
            " ON sessions(pinned DESC, updated_at DESC)")
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_sessions_branch"
            " ON sessions(git_branch)")
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_sessions_archived"
            " ON sessions(archived)")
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
            " created_at REAL NOT NULL)")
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

    # -- helpers -----------------------------------------------------------
    def _redact(self, text: str) -> str:
        if not text:
            return text
        if not self.redact:
            return text
        return self._redact_always(text)

    @staticmethod
    def _redact_always(text: str) -> str:
        """`safety.redact` + `security.redact_secrets_in_text`, never skipped.

        A distilled summary handed to another model is a new egress point, so
        it is redacted even when a store was opened with `redact=False`.
        """
        if not text:
            return text
        from . import safety, security
        try:
            return security.redact_secrets_in_text(safety.redact(text))
        except (ImportError, OSError, ValueError, TypeError, RuntimeError) as exc:
            logger.debug("Full session-store redaction failed: %s", exc)
            try:
                return safety.redact(text)
            except (OSError, ValueError, TypeError, RuntimeError) as fallback_exc:
                logger.debug("Fallback session-store redaction failed: %s", fallback_exc)
                return text

    def _redact_data(self, value: Any) -> Any:
        """Recursively redact every string in a JSON-ish value (BUG-5105).

        `metadata` is free-form caller data (tool payloads, handoff notes), so
        a secret can hide in a nested dict or list; redact the leaves, never
        only `str(metadata)` (which would double-escape JSON and defeat the
        patterns)."""
        if not self.redact:
            return value
        if isinstance(value, str):
            return self._redact(value)
        if isinstance(value, dict):
            return {(self._redact(k) if isinstance(k, str) else k):
                    self._redact_data(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [self._redact_data(v) for v in value]
        if isinstance(value, set):
            return [self._redact_data(v) for v in value]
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
    def _session_from_row(row: sqlite3.Row | None) -> SessionRecord | None:
        if row is None:
            return None
        return SessionRecord(
            session_id=str(row["session_id"]),
            project_root=str(row["project_root"]),
            title=str(row["title"]),
            mode=str(row["mode"]),
            active_branch=str(row["active_branch"]),
            head_turn_id=str(row["head_turn_id"]) if row["head_turn_id"] else None,
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
            metadata=SessionStore._loads(row["metadata_json"]),
            pinned=bool(row["pinned"]) if "pinned" in row.keys() else False,
            archived=bool(row["archived"]) if "archived" in row.keys() else False,
            git_branch=str(row["git_branch"]) if "git_branch" in row.keys() else "",
            pr_url=str(row["pr_url"]) if "pr_url" in row.keys() else "",
        )

    @staticmethod
    def _branch_from_row(row: sqlite3.Row | None) -> BranchRecord | None:
        if row is None:
            return None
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
        )

    @staticmethod
    def _turn_from_row(row: sqlite3.Row | None) -> TurnNode | None:
        if row is None:
            return None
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
            created_at=float(row["created_at"]),
            metadata=SessionStore._loads(row["metadata_json"]),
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
        raw_title = str(title or "").strip()
        if "\n" in raw_title or "\r" in raw_title:
            raw_title = " ".join(raw_title.split())
        title = self._redact(raw_title)
        branch = str(git_branch or "").strip()
        # Best-effort current-branch detection (outside `self._lock`: git is a
        # subprocess and must never run while the store lock is held).
        if not branch and self.root is not None:
            branch = self._detect_git_branch()
        pr = self._redact(str(pr_url or "").strip())
        with self.write_transaction():
            self._create_session_tx(sid, root_posix, title, mode, branch, pr,
                                    now, self._redact_json(metadata), pinned)
        return self.get_session(sid)  # type: ignore[return-value]

    def _create_session_tx(self, sid: str, root_posix: str, title: str,
                           mode: str, branch: str, pr: str, now: float,
                           metadata_json: str, pinned: bool) -> None:
        """INSERT the session + default branch rows (caller holds a
        ``write_transaction``)."""
        self._conn.execute(
            "INSERT OR IGNORE INTO sessions"
            "(session_id, project_root, title, mode, active_branch,"
            " head_turn_id, created_at, updated_at, metadata_json,"
            " pinned, archived, git_branch, pr_url)"
            " VALUES (?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, 0, ?, ?)",
            (sid, root_posix, title, mode, _DEFAULT_BRANCH, now, now,
             metadata_json, 1 if pinned else 0, branch, pr))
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
                      git_branch: str = "", pr_url: str = "") -> list[SessionRecord]:
        """Sessions ordered by ``pinned DESC, updated_at DESC, rowid DESC``."""
        limit = max(0, int(limit or 20))
        mode = str(mode or "").strip()
        branch = str(git_branch or "").strip()
        pr = str(pr_url or "").strip()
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
        sql = "SELECT * FROM sessions"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY pinned DESC, updated_at DESC, rowid DESC LIMIT ?"
        params.append(limit)
        if self._missing:
            return []
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [s for s in (self._session_from_row(r) for r in rows) if s is not None]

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

    # -- full-text search --------------------------------------------------
    def search(self, query: str, *, limit: int = 20,
               include_archived: bool = False, git_branch: str = "",
               pr_url: str = "") -> list[SearchHit]:
        """FTS5 search over turn content plus session-title matching.

        Returns `SearchHit` records with a bounded (<= 200 char) redacted
        snippet. When FTS5 is unavailable the same query degrades to a
        parameterized `LIKE` scan (rank 0.0)."""
        q = str(query or "").strip()
        if not q or self._missing:
            return []
        limit = max(1, int(limit or 20))
        branch = str(git_branch or "").strip()
        pr = str(pr_url or "").strip()
        with self._lock:
            if self._fts5_enabled:
                hits = self._search_fts5(q, limit, include_archived, branch, pr)
            else:
                hits = self._search_like(q, limit, include_archived, branch, pr)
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

    def _session_filters(self, include_archived: bool, branch: str, pr: str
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
        clause = (" AND " + " AND ".join(where)) if where else ""
        return clause, params

    def _search_fts5(self, q: str, limit: int, include_archived: bool,
                     branch: str, pr: str) -> list[SearchHit]:
        clause, params = self._session_filters(include_archived, branch, pr)
        match = self._fts5_match(q)
        sql = (
            "SELECT t.turn_id, t.role, s.session_id, s.title,"
            " s.project_root, s.mode, s.git_branch, s.pr_url, s.pinned,"
            " s.archived, s.updated_at, s.metadata_json, bm25(turns_fts) AS rank,"
            " snippet(turns_fts, 3, '', '', '…', 24) AS snip"
            " FROM turns_fts"
            " JOIN turns t ON t.turn_id = turns_fts.turn_id"
            " JOIN sessions s ON s.session_id = t.session_id"
            f" WHERE turns_fts MATCH ?{clause}"
            " ORDER BY rank ASC LIMIT ?")
        rows = self._conn.execute(sql, [match, *params, limit]).fetchall()
        hits = [
            SearchHit(
                session_id=str(r["session_id"]),
                title=str(r["title"]),
                project_root=str(r["project_root"]),
                mode=str(r["mode"]),
                git_branch=str(r["git_branch"]),
                pr_url=str(r["pr_url"]),
                pinned=bool(r["pinned"]),
                archived=bool(r["archived"]),
                updated_at=float(r["updated_at"]),
                turn_id=str(r["turn_id"]),
                role=str(r["role"]),
                snippet=self._redact(self._bounded_snippet(r["snip"])),
                rank=float(r["rank"] or 0.0),
                metadata=self._loads(r["metadata_json"]),
            )
            for r in rows
        ]
        hits.extend(self._search_titles(q, limit, include_archived, branch, pr,
                                         seen={h.session_id for h in hits}))
        return hits

    def _search_titles(self, q: str, limit: int, include_archived: bool,
                       branch: str, pr: str,
                       seen: set[str] | None = None) -> list[SearchHit]:
        seen = seen or set()
        clause, params = self._session_filters(include_archived, branch, pr)
        needle = "%" + q.replace("\\", "\\\\").replace("%", "\\%") \
                     .replace("_", "\\_") + "%"
        sql = ("SELECT * FROM sessions s WHERE s.title LIKE ? ESCAPE '\\'"
               f"{clause}"
               " ORDER BY s.pinned DESC, s.updated_at DESC, s.rowid DESC"
               " LIMIT ?")
        rows = self._conn.execute(sql, [needle, *params, limit]).fetchall()
        hits: list[SearchHit] = []
        for r in rows:
            sid = str(r["session_id"])
            if sid in seen:
                continue
            hits.append(SearchHit(
                session_id=sid,
                title=str(r["title"]),
                project_root=str(r["project_root"]),
                mode=str(r["mode"]),
                git_branch=str(r["git_branch"]),
                pr_url=str(r["pr_url"]),
                pinned=bool(r["pinned"]),
                archived=bool(r["archived"]),
                updated_at=float(r["updated_at"]),
                turn_id="",
                role="title",
                snippet=self._redact(self._bounded_snippet(r["title"])),
                rank=0.0,
                metadata=self._loads(r["metadata_json"]),
            ))
        return hits

    def _search_like(self, q: str, limit: int, include_archived: bool,
                     branch: str, pr: str) -> list[SearchHit]:
        clause, params = self._session_filters(include_archived, branch, pr)
        needle = "%" + q.replace("\\", "\\\\").replace("%", "\\%") \
                     .replace("_", "\\_") + "%"
        sql = ("SELECT t.turn_id, t.role, t.content, s.session_id, s.title,"
               " s.project_root, s.mode, s.git_branch, s.pr_url, s.pinned,"
               " s.archived, s.updated_at, s.metadata_json"
               " FROM turns t JOIN sessions s ON s.session_id = t.session_id"
               f" WHERE t.content LIKE ? ESCAPE '\\'{clause}"
               " ORDER BY s.pinned DESC, s.updated_at DESC, t.rowid DESC"
               " LIMIT ?")
        rows = self._conn.execute(sql, [needle, *params, limit]).fetchall()
        hits = [
            SearchHit(
                session_id=str(r["session_id"]),
                title=str(r["title"]),
                project_root=str(r["project_root"]),
                mode=str(r["mode"]),
                git_branch=str(r["git_branch"]),
                pr_url=str(r["pr_url"]),
                pinned=bool(r["pinned"]),
                archived=bool(r["archived"]),
                updated_at=float(r["updated_at"]),
                turn_id=str(r["turn_id"]),
                role=str(r["role"]),
                snippet=self._redact(self._bounded_snippet(
                    self._make_snippet(str(r["content"]), q))),
                rank=0.0,
                metadata=self._loads(r["metadata_json"]),
            )
            for r in rows
        ]
        hits.extend(self._search_titles(q, limit, include_archived, branch, pr,
                                         seen={h.session_id for h in hits}))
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
                tokens_out=tokens_out, cost_usd=cost_usd, metadata=metadata)

    def _append_turn_tx(self, sid: str, role: str, content: str, *,
                        branch_name: str | None = None,
                        parent_turn_id: str | None = None,
                        model: str = "", profile: str = "",
                        checkpoint_id: str = "", tokens_in: int = 0,
                        tokens_out: int = 0, cost_usd: float = 0.0,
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
        self._conn.execute(
            "INSERT INTO turns"
            "(turn_id, session_id, branch_name, parent_turn_id, seq,"
            " role, content, model, profile, checkpoint_id, tokens_in,"
            " tokens_out, cost_usd, created_at, metadata_json)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (tid, sid, branch, parent, seq, role, redacted,
             str(model or ""), str(profile or ""), str(checkpoint_id or ""),
             int(tokens_in or 0), int(tokens_out or 0), float(cost_usd or 0.0),
             now, self._redact_json(metadata)))
        self._conn.execute(
            "INSERT INTO branches(session_id, branch_name, head_turn_id,"
            " parent_branch, fork_turn_id, summary, worktree_path,"
            " worktree_branch, created_at)"
            " VALUES (?, ?, ?, NULL, NULL, '', '', '', ?)"
            " ON CONFLICT(session_id, branch_name) DO UPDATE SET"
            " head_turn_id = excluded.head_turn_id",
            (sid, branch, tid, now))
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
                    create_worktree: bool = False) -> BranchRecord:
        sid = str(session_id or "")
        name = self._safe_branch_name(new_branch)
        if not name:
            raise ValueError("branch name is empty")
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
            else:
                # `/fork NAME` without a turn id starts at the active branch's
                # current head (docs/USAGE.md), not at an empty context.
                branch = self._get_branch(sid, sess.active_branch)
                head_id = (branch.head_turn_id if branch is not None
                           else sess.head_turn_id)
                if head_id:
                    fork_turn = self.get_turn(head_id)
                    if fork_turn is not None and fork_turn.session_id != sid:
                        fork_turn = None
            parent_branch = fork_turn.branch_name if fork_turn else sess.active_branch
            head = fork_turn.turn_id if fork_turn else None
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
        with self.write_transaction():
            self._conn.execute(
                "INSERT INTO branches(session_id, branch_name, head_turn_id,"
                " parent_branch, fork_turn_id, summary, worktree_path,"
                " worktree_branch, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(session_id, branch_name) DO UPDATE SET"
                " head_turn_id = excluded.head_turn_id,"
                " parent_branch = excluded.parent_branch,"
                " fork_turn_id = excluded.fork_turn_id,"
                " summary = excluded.summary,"
                " worktree_path = excluded.worktree_path,"
                " worktree_branch = excluded.worktree_branch",
                (sid, name, head, parent_branch,
                 fork_turn.turn_id if fork_turn else None,
                 self._redact(str(summary or "")), worktree_path,
                 worktree_branch, now))
        return self._get_branch(sid, name)  # type: ignore[return-value]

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
                    " metadata_json) VALUES (?, ?, ?, ?, ?, NULL, ?, ?, ?)",
                    (new_sid, src.project_root, new_title, src.mode,
                     _DEFAULT_BRANCH, _now(), _now(),
                     self._redact_json(dict(src.metadata))))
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

        text = self._redact_always("\n".join(lines).strip())
        text, truncated = self._summary_truncate(text, limit)
        return {
            "ok": True,
            "session_id": sess.session_id,
            "title": sess.title,
            "mode": sess.mode,
            "git_branch": sess.git_branch,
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
        archive_id = _new_id("cmp")
        now = _now()
        with self.write_transaction():
            self._conn.execute(
                "INSERT INTO compaction_archives"
                "(archive_id, session_id, branch_name, regime, pre_turn_id,"
                " tokens_before, tokens_after, prefix_hash,"
                " archived_messages_json, handoff_brief, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (archive_id, sid, branch, regime, str(pre_turn_id or ""),
                 int(tokens_before or 0), int(tokens_after or 0),
                 str(prefix_hash or ""), payload,
                 self._redact(str(handoff_brief or "")), now))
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
                base = config_mod.USER_STATE_DIR / GLOBAL_SESSIONS_SUBDIR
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
        lines = []
        for t in turns:
            rec = {
                "turn_id": t.turn_id, "session_id": t.session_id,
                "branch_name": t.branch_name, "parent_turn_id": t.parent_turn_id,
                "seq": t.seq, "role": t.role, "content": t.content,
                "model": t.model, "profile": t.profile,
                "checkpoint_id": t.checkpoint_id, "tokens_in": t.tokens_in,
                "tokens_out": t.tokens_out, "cost_usd": t.cost_usd,
                "created_at": t.created_at, "metadata": t.metadata,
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
