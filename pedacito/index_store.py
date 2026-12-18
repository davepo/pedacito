"""SQLite WAL + FTS5 backing store for the project index (``index.db``).

    from . import index_store
    with index_store.IndexStore(root) as store:
        store.upsert_file("src/app.py", chunks, file_hash=..., mtime_ns=...,
                          size=..., imports=..., file_summary=...)
        for score, chunk in store.search_fts("retry backoff"):
            ...

One local SQLite database (WAL mode, ``synchronous = NORMAL``,
``foreign_keys = ON``, ``secure_delete = ON``, ``busy_timeout = 5000`` --
applied in that safe order by ``sqlite_store.connect``) holds every indexed
file and its chunks at ``<root>/.pedacito/index.db``.  Full-text search uses
an FTS5 virtual table (``unicode61`` tokenizer) with ``bm25`` ranking and
field weights mirroring ``search.FIELD_WEIGHTS``; when a SQLite build lacks
FTS5 the same query degrades transparently to a parameterized ``LIKE`` scan
over the ``chunks`` table.

The store is thread-safe (a single connection guarded by an ``RLock``,
shared with ``SessionStore`` through ``sqlite_store.SQLiteStore``) and must
be closed -- via ``with IndexStore(root) as store:`` or an explicit
``.close()`` -- so the WAL ``.db`` / ``.db-wal`` / ``.db-shm`` handles are
released before a Windows temp-dir cleanup can hold them open.

``IndexStore(root, read_only=True)`` opens the database without any DDL or
meta writes (WP-9004 / ARCH-11): ``Index.load`` inspects the index without
dirtying it, and an accidental write fails loudly (``query_only``).

Chunk ``source`` text is never persisted: it stays ``""`` and is hydrated
lazily by ``Index.hydrate`` when a unit is actually read.
"""

from __future__ import annotations

import functools
import json
import logging
import sqlite3
import time
from dataclasses import dataclass, fields as dataclass_fields
from pathlib import Path
from typing import Any

from .chunker import Chunk
from .sqlite_store import SQLiteStore

logger = logging.getLogger(__name__)

INDEX_DIR = ".pedacito"
INDEX_DB_FILE = "index.db"
INDEX_DB_SCHEMA_VERSION = 1
_SUPPORTED_SCHEMA_VERSIONS = frozenset({"1", "2"})
# `PRAGMA user_version` marker, written on open so a reopened DB can be told
# apart from a pre-FTS5 / pre-symbol_edges one. Kept separate from
# `meta.schema_version` (which describes the core table layout) so additive
# upgrades never break v1 compatibility or force a destructive rebuild.
INDEX_DB_USER_VERSION = 3

# Field weights for FTS5 bm25 ranking, in FTS column order.  They mirror
# `search.FIELD_WEIGHTS` so a SQLite-backed query ranks the same way the
# in-memory BM25 index does: name (qualname) > signature > path > summary text
# > referenced names > lexical body.
_FTS_COLUMNS = ("qualname", "signature", "file", "summary_doc", "refs",
                "lex_text")
_FTS_WEIGHTS = (3.0, 1.5, 1.0, 1.0, 0.6, 0.3)

_CHUNK_FIELDS = {f.name for f in dataclass_fields(Chunk)}

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS files (
    rel TEXT PRIMARY KEY,
    hash TEXT NOT NULL,
    mtime_ns INTEGER NOT NULL,
    size INTEGER NOT NULL,
    is_reference INTEGER NOT NULL DEFAULT 0,
    summary TEXT NOT NULL DEFAULT '',
    imports_json TEXT NOT NULL DEFAULT '[]'
);

CREATE TABLE IF NOT EXISTS chunks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    file TEXT NOT NULL REFERENCES files(rel) ON DELETE CASCADE,
    qualname TEXT NOT NULL,
    qualname_lower TEXT NOT NULL,
    kind TEXT NOT NULL,
    start_line INTEGER NOT NULL,
    end_line INTEGER NOT NULL,
    scope_end INTEGER NOT NULL DEFAULT 0,
    signature TEXT NOT NULL DEFAULT '',
    decorators_json TEXT NOT NULL DEFAULT '[]',
    docline TEXT NOT NULL DEFAULT '',
    calls_json TEXT NOT NULL DEFAULT '[]',
    imports_json TEXT NOT NULL DEFAULT '[]',
    members_json TEXT NOT NULL DEFAULT '[]',
    lex_text TEXT NOT NULL DEFAULT '',
    parent TEXT NOT NULL DEFAULT '',
    part_of TEXT NOT NULL DEFAULT '',
    part INTEGER NOT NULL DEFAULT 1,
    sha TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_chunks_file ON chunks(file);
CREATE INDEX IF NOT EXISTS idx_chunks_qualname ON chunks(qualname);
CREATE INDEX IF NOT EXISTS idx_chunks_qualname_lower ON chunks(qualname_lower);

CREATE TABLE IF NOT EXISTS chunk_calls (
    call_name TEXT NOT NULL,
    chunk_id INTEGER NOT NULL REFERENCES chunks(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_chunk_calls_name ON chunk_calls(call_name);
CREATE INDEX IF NOT EXISTS idx_chunk_calls_chunk_id ON chunk_calls(chunk_id);

CREATE TABLE IF NOT EXISTS symbol_edges (
    src_file TEXT NOT NULL REFERENCES files(rel) ON DELETE CASCADE,
    dst_file TEXT NOT NULL,
    edge_kind TEXT NOT NULL,
    symbol_name TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (src_file, dst_file, edge_kind, symbol_name)
);

CREATE INDEX IF NOT EXISTS idx_symbol_edges_src ON symbol_edges(src_file);
CREATE INDEX IF NOT EXISTS idx_symbol_edges_dst ON symbol_edges(dst_file);
CREATE INDEX IF NOT EXISTS idx_symbol_edges_kind ON symbol_edges(edge_kind);
"""

# Every index the cascade-delete / caller-lookup / symbol-edge hot paths
# depend on. A populated DB opened writable must gain any missing one without
# wiping data, even when `meta.schema_version` already matches.
_REQUIRED_INDEXES = (
    "idx_chunks_file",
    "idx_chunks_qualname",
    "idx_chunks_qualname_lower",
    "idx_chunk_calls_name",
    "idx_chunk_calls_chunk_id",
    "idx_symbol_edges_src",
    "idx_symbol_edges_dst",
    "idx_symbol_edges_kind",
)

# Core tables the schema must carry (checked so a partially-built or v0.9.2 DB
# self-heals additively with `_SCHEMA_SQL` on writable open).
_REQUIRED_TABLES = ("meta", "files", "chunks", "chunk_calls", "symbol_edges")


@dataclass(frozen=True)
class IndexStats:
    file_count: int
    chunk_count: int
    db_bytes: int
    fts5_enabled: bool
    schema_version: int
    updated_at: float


def _db_path(root: Path, db_path: Path | None = None) -> Path:
    """The SQLite path under the active instance's project state dir."""
    if db_path is not None:
        return Path(db_path)
    from . import instance_paths
    return instance_paths.project_state_dir(Path(root)) / INDEX_DB_FILE


def _dumps(value: Any) -> str:
    try:
        return json.dumps(value or [], ensure_ascii=False)
    except (TypeError, ValueError):
        return "[]"


def _loads(raw: str | None) -> list[Any]:
    try:
        data = json.loads(raw or "[]")
        return data if isinstance(data, list) else []
    except (ValueError, TypeError):
        return []


@functools.lru_cache(maxsize=1)
def _redact_impl() -> tuple[Any, Any]:
    """Resolve ``(safety.redact, security.redact_secrets_in_text)`` once.

    Lazily imported and cached so the per-chunk insert loop never re-imports
    the security stack: the ``from . import safety, security`` that used to run
    on every ``_redact`` call (3x per chunk) is hoisted out of the hot loop.
    """
    from . import safety, security
    return safety.redact, security.redact_secrets_in_text


class IndexStore(SQLiteStore):
    """Thread-safe SQLite WAL + FTS5 backing store at ``<root>/.pedacito/index.db``."""

    def __init__(self, root: Path, *, db_path: Path | None = None,
                 read_only: bool = False) -> None:
        self.root = Path(root)
        super().__init__(_db_path(self.root, db_path), read_only=read_only)
        self._fts5_enabled = True
        if self._read_only:
            # ARCH-11: a read-only open runs NO DDL, NO FTS backfill and NO
            # meta/user_version writes -- inspecting the index must never
            # dirty the database bytes. FTS availability is probed, not built.
            self._detect_fts_read_only()
            return
        with self._lock:
            # Guard the DDL/meta writes: a no-op reopen of an up-to-date
            # database must not take a page-1 write lock (or rewrite the
            # user_version / meta rows). The schema is (re)applied -- and any
            # missing required index created without wiping data -- only when
            # the version, root or an index is actually absent. This is what
            # lets a populated v0.8.1/v0.9.0 DB (schema_version == 1 but no
            # `idx_chunk_calls_chunk_id`) self-heal on its next writable open.
            if not self._schema_is_current():
                self._conn.executescript(_SCHEMA_SQL)
            self._create_fts()
            self._backfill_fts()
            self._ensure_meta()
            self._conn.commit()

    def _required_indexes_present(self) -> bool:
        """Whether every index the hot paths depend on already exists."""
        try:
            existing = {
                row[0] for row in self._conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'index'"
                ).fetchall()
            }
        except sqlite3.Error:
            return False
        return all(idx in existing for idx in _REQUIRED_INDEXES)

    def _schema_is_current(self) -> bool:
        """True when the DB already matches the expected schema version,
        user_version, root and required tables/indexes (no DDL/meta writes
        needed)."""
        try:
            uv = int(self._conn.execute("PRAGMA user_version").fetchone()[0] or 0)
        except (sqlite3.Error, TypeError, ValueError):
            return False
        if uv != INDEX_DB_USER_VERSION:
            return False
        try:
            tables = {
                row[0] for row in self._conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
        except sqlite3.Error:
            return False
        if not all(t in tables for t in _REQUIRED_TABLES):
            return False
        row = self._conn.execute(
            "SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
        if row is None or str(row[0]) not in _SUPPORTED_SCHEMA_VERSIONS:
            return False
        row = self._conn.execute(
            "SELECT value FROM meta WHERE key = 'root'").fetchone()
        if row is None or str(row[0]) != str(self.root):
            return False
        return self._required_indexes_present()

    def _ensure_meta(self) -> None:
        """Stamp `user_version` / `meta` only when they differ (a no-op reopen
        must not rewrite page 1)."""
        uv = int(self._conn.execute("PRAGMA user_version").fetchone()[0] or 0)
        if uv != INDEX_DB_USER_VERSION:
            self._conn.execute(f"PRAGMA user_version = {INDEX_DB_USER_VERSION}")
        row = self._conn.execute(
            "SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
        if row is None or str(row[0]) not in _SUPPORTED_SCHEMA_VERSIONS:
            self._conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
                ("schema_version", str(INDEX_DB_SCHEMA_VERSION)))
        row = self._conn.execute(
            "SELECT value FROM meta WHERE key = 'root'").fetchone()
        if row is None or str(row[0]) != str(self.root):
            self._conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
                ("root", str(self.root)))

    def _detect_fts_read_only(self) -> None:
        """Whether the existing database carries a usable ``chunks_fts``
        (no writes): the table must exist AND this SQLite build must be able
        to query the fts5 module."""
        if self._missing:
            self._fts5_enabled = False
            return
        try:
            row = self._conn.execute(
                "SELECT name FROM sqlite_master"
                " WHERE type = 'table' AND name = 'chunks_fts'").fetchone()
            if row is None:
                self._fts5_enabled = False
                return
            self._conn.execute("SELECT rowid FROM chunks_fts LIMIT 1").fetchone()
        except sqlite3.Error:
            self._fts5_enabled = False

    # -- lifecycle ---------------------------------------------------------
    # close() / __enter__ / __exit__ are inherited from SQLiteStore.

    @property
    def fts5_enabled(self) -> bool:
        return self._fts5_enabled

    # -- FTS5 schema (with graceful fallback) -----------------------------
    def _create_fts(self) -> None:
        try:
            self._conn.execute(
                "CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5("
                "qualname, signature, file, summary_doc, refs, lex_text,"
                " tokenize='unicode61')")
            self._conn.execute(
                "CREATE TRIGGER IF NOT EXISTS trg_chunks_ai AFTER INSERT ON chunks"
                " BEGIN"
                " INSERT INTO chunks_fts(rowid, qualname, signature, file,"
                " summary_doc, refs, lex_text)"
                " VALUES (new.id, new.qualname, new.signature, new.file,"
                " new.summary || ' ' || new.docline,"
                " new.calls_json || ' ' || new.members_json, new.lex_text); END")
            self._conn.execute(
                "CREATE TRIGGER IF NOT EXISTS trg_chunks_ad AFTER DELETE ON chunks"
                " BEGIN"
                " DELETE FROM chunks_fts WHERE rowid = old.id; END")
            self._conn.execute(
                "CREATE TRIGGER IF NOT EXISTS trg_chunks_au AFTER UPDATE ON chunks"
                " BEGIN"
                " DELETE FROM chunks_fts WHERE rowid = old.id;"
                " INSERT INTO chunks_fts(rowid, qualname, signature, file,"
                " summary_doc, refs, lex_text)"
                " VALUES (new.id, new.qualname, new.signature, new.file,"
                " new.summary || ' ' || new.docline,"
                " new.calls_json || ' ' || new.members_json, new.lex_text); END")
        except sqlite3.OperationalError:
            # A SQLite build without FTS5 raises on the virtual-table probe;
            # drop any partial FTS objects and fall back to LIKE search.
            self._fts5_enabled = False
            self._drop_fts()

    def _drop_fts(self) -> None:
        for trig in ("trg_chunks_au", "trg_chunks_ad", "trg_chunks_ai"):
            try:
                self._conn.execute(f"DROP TRIGGER IF EXISTS {trig}")
            except sqlite3.OperationalError:
                pass
        try:
            self._conn.execute("DROP TABLE IF EXISTS chunks_fts")
        except sqlite3.OperationalError:
            pass

    def _backfill_fts(self) -> int:
        """Populate ``chunks_fts`` from any ``chunks`` rows that predate the
        FTS index (a pre-FTS5 DB reopened with FTS5 enabled, or an earlier run
        on a SQLite build without FTS5). Idempotent and cheap: it returns 0 as
        soon as the FTS table already covers every chunk. Returns the number of
        rows (re)indexed.

        WP-8102 (F4): any schema drift in ``chunks_fts`` degrades cleanly to 0
        (mirroring ``_create_fts``'s graceful fallback) instead of crashing
        ``IndexStore.__init__``."""
        if not self._fts5_enabled:
            return 0
        try:
            total = int(self._conn.execute(
                "SELECT COUNT(*) FROM chunks").fetchone()[0])
            if not total:
                return 0
            fts = int(self._conn.execute(
                "SELECT COUNT(*) FROM chunks_fts").fetchone()[0])
            if fts >= total:
                return 0
            # Rebuild the whole FTS table (a partial index cannot be trusted),
            # then re-insert every chunk under its own `id` as the FTS rowid
            # (matching the AFTER INSERT trigger's `new.id`).
            self._conn.execute("DELETE FROM chunks_fts")
            cur = self._conn.execute(
                "INSERT INTO chunks_fts(rowid, qualname, signature, file,"
                " summary_doc, refs, lex_text)"
                " SELECT id, qualname, signature, file,"
                " summary || ' ' || docline,"
                " calls_json || ' ' || members_json, lex_text FROM chunks")
            return int(cur.rowcount)
        except (sqlite3.OperationalError, sqlite3.DatabaseError):
            return 0

    # -- redaction --------------------------------------------------------
    @staticmethod
    def _redact(text: str) -> str:
        """Redact secret-looking values before persistence (safety + security)."""
        if not text:
            return text
        try:
            safe_redact, secret_redact = _redact_impl()
            return secret_redact(safe_redact(text))
        except (ImportError, OSError, ValueError, TypeError, RuntimeError) as exc:
            logger.debug("Full index-store redaction failed: %s", exc)
            try:
                from . import safety
                return safety.redact(text)
            except (ImportError, OSError, ValueError, TypeError, RuntimeError) as fallback_exc:
                logger.debug("Fallback index-store redaction failed: %s", fallback_exc)
                return text

    # -- read helpers -----------------------------------------------------
    @staticmethod
    def _chunk_from_row(row: sqlite3.Row | None) -> Chunk | None:
        if row is None:
            return None
        return Chunk(
            file=str(row["file"]),
            qualname=str(row["qualname"]),
            kind=str(row["kind"]),
            start=int(row["start_line"]),
            end=int(row["end_line"]),
            scope_end=int(row["scope_end"]),
            signature=str(row["signature"]),
            decorators=_loads(row["decorators_json"]),
            docline=str(row["docline"]),
            calls=_loads(row["calls_json"]),
            imports=_loads(row["imports_json"]),
            members=_loads(row["members_json"]),
            lex=str(row["lex_text"]).split() if row["lex_text"] else [],
            parent=str(row["parent"]),
            part_of=str(row["part_of"]),
            part=int(row["part"]),
            sha=str(row["sha"]),
            summary=str(row["summary"]),
        )

    @staticmethod
    def _file_meta(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "hash": str(row["hash"]),
            "mtime_ns": int(row["mtime_ns"]),
            "size": int(row["size"]),
            "is_reference": bool(row["is_reference"]),
            "summary": str(row["summary"]),
            "imports": _loads(row["imports_json"]),
        }

    # -- stats / listing --------------------------------------------------
    def stats(self) -> IndexStats:
        with self._lock:
            file_count = int(self._conn.execute(
                "SELECT COUNT(*) FROM files").fetchone()[0])
            chunk_count = int(self._conn.execute(
                "SELECT COUNT(*) FROM chunks").fetchone()[0])
            row = self._conn.execute(
                "SELECT value FROM meta WHERE key = 'updated_at'").fetchone()
            updated_at = float(row[0]) if row else 0.0
            try:
                db_bytes = self._db_path.stat().st_size
            except OSError:
                db_bytes = 0
            return IndexStats(
                file_count=file_count,
                chunk_count=chunk_count,
                db_bytes=db_bytes,
                fts5_enabled=self._fts5_enabled,
                schema_version=INDEX_DB_SCHEMA_VERSION,
                updated_at=updated_at,
            )

    def list_files(self) -> list[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT rel FROM files ORDER BY rel").fetchall()
        return [str(r["rel"]) for r in rows]

    def get_file_meta(self, rel: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM files WHERE rel = ?", (rel,)).fetchone()
        return self._file_meta(row) if row is not None else None

    def get_all_file_meta(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM files").fetchall()
        return {str(r["rel"]): self._file_meta(r) for r in rows}

    def get_chunks_for_file(self, rel: str) -> list[Chunk]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM chunks WHERE file = ? ORDER BY start_line, id",
                (rel,)).fetchall()
        return [c for c in (self._chunk_from_row(r) for r in rows) if c is not None]

    def get_all_chunks(self) -> list[Chunk]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM chunks ORDER BY file, start_line, id").fetchall()
        return [c for c in (self._chunk_from_row(r) for r in rows) if c is not None]

    # -- symbol / caller lookup -------------------------------------------
    def find_by_qualname(self, symbol: str) -> list[Chunk]:
        s = (symbol or "").strip()
        if not s:
            return []
        low = s.lower()
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM chunks WHERE qualname = ?", (s,)).fetchall()
            if not rows:
                rows = self._conn.execute(
                    "SELECT * FROM chunks WHERE qualname_lower = ?",
                    (low,)).fetchall()
            if not rows:
                # Every dotted suffix of the lower-cased qualname (method names
                # indexed whole are matched through the class that declares
                # them, like Index.find_symbol).
                rows = self._conn.execute(
                    "SELECT * FROM chunks WHERE qualname_lower = ?"
                    " OR qualname_lower LIKE ?", (low, "%." + low)).fetchall()
                if not rows:
                    base = s.split(".")[-1]
                    rows = self._conn.execute(
                        "SELECT * FROM chunks WHERE members_json LIKE ?",
                        ('%"' + base + '"%',)).fetchall()
        return [c for c in (self._chunk_from_row(r) for r in rows) if c is not None]

    def find_by_call(self, symbol: str) -> list[Chunk]:
        s = (symbol or "").strip()
        if not s:
            return []
        base = s.split(".")[-1]
        with self._lock:
            exact: list[Chunk] = []
            bare: list[Chunk] = []
            if "." in s:
                exact = self._call_chunks(s)
            bare = self._call_chunks(base)
        # WP-9004: dedupe by content identity, not id() -- every lookup
        # builds fresh Chunk objects, so id()-based dedupe never matched and
        # a chunk calling both `mod.fn` and `fn` came back twice.
        out: list[Chunk] = []
        seen: set[tuple[str, str, int, int]] = set()
        for c in exact + bare:
            key = (c.file, c.qualname, c.start, c.end)
            if key not in seen:
                seen.add(key)
                out.append(c)
        return out

    def _call_chunks(self, name: str) -> list[Chunk]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT c.* FROM chunks c JOIN chunk_calls cc ON cc.chunk_id = c.id"
                " WHERE cc.call_name = ? ORDER BY c.file, c.start_line, c.id",
                (name,)).fetchall()
        return [c for c in (self._chunk_from_row(r) for r in rows) if c is not None]

    def _has_symbol_edges(self) -> bool:
        """True when the additive ``symbol_edges`` table exists in this DB."""
        if self._missing or self._conn is None:
            return False
        try:
            row = self._conn.execute(
                "SELECT 1 FROM sqlite_master"
                " WHERE type = 'table' AND name = 'symbol_edges'"
            ).fetchone()
            return row is not None
        except sqlite3.Error:
            return False

    def get_meta(self, key: str, default: str = "") -> str:
        """Read one metadata string (read-only safe; returns ``default`` if absent)."""
        if self._missing or self._conn is None:
            return default
        with self._lock:
            try:
                row = self._conn.execute(
                    "SELECT value FROM meta WHERE key = ?", (str(key),)
                ).fetchone()
                return str(row[0]) if row is not None else default
            except sqlite3.Error:
                return default

    def set_meta(self, key: str, value: str) -> None:
        """Persist one metadata string inside a write transaction."""
        with self.write_transaction():
            self._conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
                (str(key), str(value)),
            )

    def get_edges_for_file(
        self, rel: str, *, edge_kind: str | None = None
    ) -> list[tuple[str, str, str, str]]:
        """Return ``(src_file, dst_file, edge_kind, symbol_name)`` rows touching ``rel``.

        Read-only safe on pre-v0.9.3 databases lacking ``symbol_edges`` (returns ``[]``).
        """
        if self._missing or self._conn is None:
            return []
        with self._lock:
            if not self._has_symbol_edges():
                return []
            try:
                if edge_kind:
                    rows = self._conn.execute(
                        "SELECT src_file, dst_file, edge_kind, symbol_name"
                        " FROM symbol_edges"
                        " WHERE (src_file = ? OR dst_file = ?) AND edge_kind = ?"
                        " ORDER BY edge_kind, src_file, dst_file, symbol_name",
                        (rel, rel, edge_kind),
                    ).fetchall()
                else:
                    rows = self._conn.execute(
                        "SELECT src_file, dst_file, edge_kind, symbol_name"
                        " FROM symbol_edges"
                        " WHERE src_file = ? OR dst_file = ?"
                        " ORDER BY edge_kind, src_file, dst_file, symbol_name",
                        (rel, rel),
                    ).fetchall()
            except sqlite3.Error:
                return []
        return [
            (str(r[0]), str(r[1]), str(r[2]), str(r[3]))
            for r in rows
        ]

    def get_all_edges(self) -> list[tuple[str, str, str, str]]:
        """Return all persisted ``(src_file, dst_file, edge_kind, symbol_name)`` rows."""
        if self._missing or self._conn is None:
            return []
        with self._lock:
            if not self._has_symbol_edges():
                return []
            try:
                rows = self._conn.execute(
                    "SELECT src_file, dst_file, edge_kind, symbol_name"
                    " FROM symbol_edges"
                    " ORDER BY src_file, dst_file, edge_kind, symbol_name"
                ).fetchall()
            except sqlite3.Error:
                return []
        return [
            (str(r[0]), str(r[1]), str(r[2]), str(r[3]))
            for r in rows
        ]

    def find_files_defining(self, names: list[str]) -> dict[str, set[str]]:
        """Targeted lookup of ``qualname_lower -> {file}`` for lazy edge resolution."""
        cleaned = sorted({str(n).strip().lower() for n in names if str(n).strip()})
        if not cleaned or self._missing or self._conn is None:
            return {}
        out: dict[str, set[str]] = {}
        with self._lock:
            for i in range(0, len(cleaned), 200):
                batch = cleaned[i:i + 200]
                placeholders = ",".join("?" * len(batch))
                rows = self._conn.execute(
                    f"SELECT DISTINCT qualname_lower, file FROM chunks"
                    f" WHERE qualname_lower IN ({placeholders})",
                    batch,
                ).fetchall()
                for r in rows:
                    out.setdefault(str(r[0]), set()).add(str(r[1]))
        return out

    def find_files_calling(self, names: list[str]) -> dict[str, set[str]]:
        """Targeted lookup of ``call_name -> {calling_file}`` via ``chunk_calls``."""
        cleaned = sorted({str(n).strip() for n in names if str(n).strip()})
        if not cleaned or self._missing or self._conn is None:
            return {}
        out: dict[str, set[str]] = {}
        with self._lock:
            for i in range(0, len(cleaned), 200):
                batch = cleaned[i:i + 200]
                placeholders = ",".join("?" * len(batch))
                rows = self._conn.execute(
                    f"SELECT DISTINCT cc.call_name, c.file"
                    f" FROM chunk_calls cc JOIN chunks c ON c.id = cc.chunk_id"
                    f" WHERE cc.call_name IN ({placeholders})",
                    batch,
                ).fetchall()
                for r in rows:
                    out.setdefault(str(r[0]), set()).add(str(r[1]))
        return out

    # -- writes -----------------------------------------------------------
    def _insert_edges(self, rel: str, edges: list[tuple[str, str, str]]) -> None:
        """Insert ``(dst_file, edge_kind, symbol_name)`` edges for ``src_file = rel``."""
        if not edges:
            return
        rows = [
            (rel, str(dst), str(kind), str(sym or ""))
            for dst, kind, sym in edges
            if dst and kind
        ]
        if rows:
            self._conn.executemany(
                "INSERT OR IGNORE INTO symbol_edges"
                "(src_file, dst_file, edge_kind, symbol_name)"
                " VALUES (?, ?, ?, ?)",
                rows,
            )

    def replace_file_edges(
        self, src_file: str, edges: list[tuple[str, str, str]]
    ) -> None:
        """Replace all outgoing ``symbol_edges`` for ``src_file`` atomically."""
        with self.write_transaction():
            self._conn.execute(
                "DELETE FROM symbol_edges WHERE src_file = ?", (src_file,)
            )
            row = self._conn.execute(
                "SELECT 1 FROM files WHERE rel = ?", (src_file,)
            ).fetchone()
            if row is not None and edges:
                self._insert_edges(src_file, list(edges))

    @staticmethod
    def _lex_text_for(c: Chunk) -> str:
        """The persisted lexical sidecar plus literal CJK runs.

        ``chunker.lex_sidecar`` is ASCII-word oriented; CJK text has no
        whitespace boundaries, so preserve each contiguous CJK run here (from
        the source when still in memory and from the chunk's metadata) so a
        literal substring query can find it after reload from SQLite."""
        from .search import cjk_runs

        parts = list(c.lex or [])
        seen = set(parts)
        extra_chars = 0
        sources = (
            getattr(c, "source", "") or "",
            c.qualname, c.signature, c.summary, c.docline, c.file,
            " ".join(c.members or ()), " ".join(c.calls or ()),
        )
        for value in sources:
            for run in cjk_runs(value):
                if run in seen:
                    continue
                if len(parts) >= 256 or extra_chars + len(run) > 4096:
                    break
                seen.add(run)
                parts.append(run)
                extra_chars += len(run)
        return " ".join(parts)

    def _insert_chunks(self, rel: str, chunks: list[Chunk]) -> None:
        """Insert a file's chunks and their ``chunk_calls`` rows.

        Hot path: reads ``cursor.lastrowid`` (no per-chunk
        ``SELECT last_insert_rowid()``), batches every ``chunk_calls`` row into
        one ``executemany``, and hoists the secret-redactor imports out of the
        per-chunk loop via the cached ``_redact_impl``."""
        cur = self._conn.cursor()
        calls_rows: list[tuple[str, int]] = []
        for c in chunks:
            cur.execute(
                "INSERT INTO chunks"
                "(file, qualname, qualname_lower, kind, start_line, end_line,"
                " scope_end, signature, decorators_json, docline, calls_json,"
                " imports_json, members_json, lex_text, parent, part_of, part,"
                " sha, summary)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (rel, c.qualname, c.qualname.lower(), c.kind, c.start, c.end,
                 c.scope_end, self._redact(c.signature),
                 _dumps(c.decorators), self._redact(c.docline),
                 _dumps(c.calls), _dumps(c.imports), _dumps(c.members),
                 self._lex_text_for(c), c.parent, c.part_of, c.part,
                 c.sha, self._redact(c.summary)))
            chunk_id = cur.lastrowid
            for name in c.calls:
                calls_rows.append((name, chunk_id))
        if calls_rows:
            cur.executemany(
                "INSERT INTO chunk_calls(call_name, chunk_id) VALUES (?, ?)",
                calls_rows)

    def upsert_file(
        self,
        rel: str,
        chunks: list[Chunk],
        *,
        file_hash: str,
        mtime_ns: int,
        size: int,
        imports: list[str],
        file_summary: str = "",
        is_reference: bool = False,
        edges: list[tuple[str, str, str]] | None = None,
    ) -> None:
        with self.write_transaction():
            self._conn.execute("DELETE FROM files WHERE rel = ?", (rel,))
            self._conn.execute(
                "INSERT INTO files(rel, hash, mtime_ns, size, is_reference,"
                " summary, imports_json) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (rel, file_hash, int(mtime_ns), int(size),
                 1 if is_reference else 0, self._redact(file_summary),
                 _dumps(imports)))
            self._insert_chunks(rel, list(chunks))
            if edges is not None:
                self._insert_edges(rel, list(edges))
            self._conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
                ("updated_at", str(time.time())))

    def upsert_files_batch(self, records: list[dict[str, Any]],
                           cancel_event=None) -> int:
        count = 0
        edge_rows: list[tuple[str, str, str, str]] = []
        with self.write_transaction():
            for rec in records:
                if cancel_event is not None and \
                        getattr(cancel_event, "is_set", lambda: False)():
                    from .llm.errors import CancelledError
                    raise CancelledError(
                        "index save cancelled (Stop pressed)")
                rel = rec["rel"]
                self._conn.execute(
                    "DELETE FROM files WHERE rel = ?", (rel,))
                self._conn.execute(
                    "INSERT INTO files(rel, hash, mtime_ns, size,"
                    " is_reference, summary, imports_json)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (rel, rec.get("file_hash", ""),
                     int(rec.get("mtime_ns", 0)), int(rec.get("size", 0)),
                     1 if rec.get("is_reference") else 0,
                     self._redact(rec.get("file_summary", "")),
                     _dumps(rec.get("imports", []))))
                self._insert_chunks(rel, list(rec.get("chunks", [])))
                rec_edges = rec.get("edges")
                if rec_edges:
                    for dst, kind, sym in rec_edges:
                        if dst and kind:
                            edge_rows.append(
                                (rel, str(dst), str(kind), str(sym or "")))
                count += 1
            if edge_rows:
                self._conn.executemany(
                    "INSERT OR IGNORE INTO symbol_edges"
                    "(src_file, dst_file, edge_kind, symbol_name)"
                    " VALUES (?, ?, ?, ?)",
                    edge_rows,
                )
            self._conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
                ("updated_at", str(time.time())))
        return count

    def remove_file(self, rel: str) -> None:
        with self.write_transaction():
            self._conn.execute("DELETE FROM files WHERE rel = ?", (rel,))
            if self._has_symbol_edges():
                self._conn.execute(
                    "DELETE FROM symbol_edges WHERE dst_file = ?", (rel,))
            self._conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
                ("updated_at", str(time.time())))

    def delete_file(self, rel: str) -> None:
        """Alias of :meth:`remove_file` (the incremental-save vocabulary)."""
        self.remove_file(rel)

    # -- full-text search -------------------------------------------------
    @staticmethod
    def _sanitize_query(query: str) -> str:
        """Strip embedded NUL bytes and ASCII control characters so SQLite's
        C API never truncates a query into an unterminated string."""
        if not query:
            return ""
        return "".join(
            " " if (ord(ch) < 32 or ord(ch) == 127) else ch
            for ch in query
        ).strip()

    @classmethod
    def _fts5_match(cls, query: str) -> str:
        """Quote every whitespace token so operator characters in user input
        can never raise ``OperationalError``."""
        clean = cls._sanitize_query(query)
        parts = ['"' + tok.replace('"', '""') + '"'
                 for tok in clean.split() if tok]
        return " ".join(parts)

    def _filters(self, kinds: set[str] | None, files: set[str] | None
                 ) -> tuple[str, list[Any]]:
        where: list[str] = []
        params: list[Any] = []
        if kinds:
            where.append("c.kind IN (%s)" % ",".join("?" * len(kinds)))
            params.extend(sorted(kinds))
        if files:
            where.append("c.file IN (%s)" % ",".join("?" * len(files)))
            params.extend(sorted(files))
        clause = (" AND " + " AND ".join(where)) if where else ""
        return clause, params

    def search_fts(
        self,
        query: str,
        *,
        limit: int = 20,
        kinds: set[str] | None = None,
        files: set[str] | None = None,
    ) -> list[tuple[float, Chunk]]:
        q = self._sanitize_query(query or "")
        if not q:
            return []
        limit = max(1, int(limit or 20))
        from .search import has_cjk
        with self._lock:
            # unicode61 treats an unbroken CJK run as one token, so a literal
            # substring query ("世界" inside "你好世界") cannot MATCH it.
            # Use the parameterized literal scan for CJK queries in both the
            # FTS and fallback paths.
            if self._fts5_enabled and not has_cjk(q):
                return self._search_fts5(q, limit, kinds, files)
            return self._search_like(q, limit, kinds, files)

    @staticmethod
    def _bm25_score(raw: float) -> float:
        """Map a raw FTS5 ``bm25()`` rank to a positive higher-is-better
        score consistent with the in-memory BM25 index.

        SQLite's bm25() returns NEGATIVE ranks (lower = better match), so
        the old ``1/(1+rank)`` inverted the ordering and raised
        ZeroDivisionError at rank == -1.0. The mapping is monotonic over
        the negative range (-5 -> 0.833 > -1 -> 0.5 > -0.5 -> 0.333), a
        zero rank (no discriminative match) scores 0.0, and a defensive
        positive rank decays as 1/(1+rank). Never divides by zero."""
        if raw < 0.0:
            mag = abs(raw)
            return mag / (1.0 + mag)
        if raw > 0.0:
            return 1.0 / (1.0 + raw)
        return 0.0

    def _search_fts5(self, q: str, limit: int, kinds: set[str] | None,
                     files: set[str] | None) -> list[tuple[float, Chunk]]:
        clause, params = self._filters(kinds, files)
        match = self._fts5_match(q)
        if not match:
            return []
        weights = ",".join(str(w) for w in _FTS_WEIGHTS)
        sql = (
            f"SELECT c.*, bm25(chunks_fts, {weights}) AS rank"
            " FROM chunks_fts JOIN chunks c ON c.id = chunks_fts.rowid"
            f" WHERE chunks_fts MATCH ?{clause}"
            " ORDER BY rank ASC, c.id ASC LIMIT ?")
        try:
            rows = self._conn.execute(sql, [match, *params, limit]).fetchall()
        except sqlite3.Error as exc:
            logger.debug("FTS5 search failed safely for query %r: %s", q, exc)
            return []
        out: list[tuple[float, Chunk]] = []
        for r in rows:
            c = self._chunk_from_row(r)
            if c is not None:
                out.append((self._bm25_score(float(r["rank"] or 0.0)), c))
        return out

    def _search_like(self, q: str, limit: int, kinds: set[str] | None,
                     files: set[str] | None) -> list[tuple[float, Chunk]]:
        from .search import has_cjk, literal_terms, query_terms
        cjk = has_cjk(q)
        terms = literal_terms(q) if cjk else query_terms(q)
        if not terms:
            return []
        clause, params = self._filters(kinds, files)
        conds: list[str] = []
        like_params: list[Any] = []
        for t in terms:
            pat = "%" + t.replace("\\", "\\\\").replace("%", "\\%") \
                       .replace("_", "\\_") + "%"
            conds.append(
                "(c.qualname LIKE ? ESCAPE '\\' OR c.signature LIKE ? ESCAPE '\\'"
                " OR c.file LIKE ? ESCAPE '\\' OR c.summary LIKE ? ESCAPE '\\'"
                " OR c.docline LIKE ? ESCAPE '\\' OR c.lex_text LIKE ? ESCAPE '\\')")
            like_params.extend([pat] * 6)
        joiner = " AND " if cjk else " OR "
        sql = (f"SELECT c.* FROM chunks c WHERE {joiner.join(conds)}{clause}"
               " ORDER BY c.file, c.start_line, c.id")
        rows = self._conn.execute(sql, [*like_params, *params]).fetchall()
        scored: list[tuple[float, Chunk]] = []
        for r in rows:
            c = self._chunk_from_row(r)
            if c is None:
                continue
            score = self._like_score(c, terms)
            if score > 0.0:
                scored.append((score, c))
        scored.sort(key=lambda kv: (-kv[0], kv[1].file, kv[1].start))
        return scored[:limit]

    @staticmethod
    def _like_score(c: Chunk, terms: list[str]) -> float:
        fields = (
            (3.0, c.qualname), (1.5, c.signature), (1.0, c.file),
            (1.0, c.summary + " " + c.docline),
            (0.6, " ".join(c.calls) + " " + " ".join(c.members)),
            (0.3, " ".join(c.lex or []) + " " + (getattr(c, "source", "") or "")),
        )
        total = 0.0
        for weight, text in fields:
            low = text.lower()
            total += weight * sum(1 for t in terms if t.lower() in low)
        return total

    def file_scores_fts(self, query: str, *, limit: int = 50) -> dict[str, float]:
        hits = self.search_fts(query, limit=400)
        per: dict[str, list[float]] = {}
        for sc, c in hits:
            per.setdefault(c.file, []).append(sc)
        out = {f: max(v) + 0.25 * sum(sorted(v, reverse=True)[1:4])
               for f, v in per.items()}
        top = sorted(out.items(), key=lambda kv: -kv[1])[:limit]
        return dict(top)
