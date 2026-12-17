"""Direct all-tag format detection, settings migration, and crash-safe recovery.

Supports direct upgrades from any prior Pedacito release (``v0.2.0`` through
``v0.9.0`` plus untagged ``v0.8.1`` ``8715e5a``) without stepping stones:

1. **Artifact-independent format detection:** inspects each artifact on disk
   independently (global user config, project ``.pedacito.toml``, project state
   config, ``.pedacito/index.json`` vs ``.pedacito/index.db``, sessions,
   checkpoints, plans, backups, and ``model_cards.json``) without inferring
   format from the installed package version.
2. **Pre-parse settings migration:** normalises known legacy/renamed keys
   (endpoint/model/credential aliases, ``disable_thinking`` / ``thinking_level``,
   ``picard_mode`` / ``persona_pack``, KV-cache and hardware aliases) before
   strict TOML parsing, preserves unknown user data and credential slots,
   applies safe defaults for absent keys, and never relaxes capability or
   sandbox booleans.
3. **Legacy JSON index rebuild & SQLite upgrade:** rebuilds a structural
   SQLite index from current disk contents when only ``index.json`` exists,
   validates the replacement DB before retiring ``index.json``, and upgrades
   existing SQLite indexes (adding missing FK indexes such as
   ``idx_chunk_calls_chunk_id`` and refreshing against disk drift while
   preserving unchanged summaries, scope, plans, checkpoints, and history).
4. **Staged backups & idempotent crash recovery:** creates ``0o700`` dirs and
   ``0o600`` backup files on POSIX, uses WAL-consistent
   ``sqlite3.Connection.backup()`` before mutating SQLite databases, and writes
   a durable ``journal.json`` so interrupted migrations resume idempotently and
   subsequent reopens are clean no-ops.
"""

from __future__ import annotations

import copy
import functools
import hashlib
import json
import logging
import os
import shutil
import sqlite3
import tempfile
import time
import tomllib
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

JOURNAL_SCHEMA_VERSION = 1
MIGRATION_DIR = "migrations"
JOURNAL_FILE = "journal.json"
BACKUPS_SUBDIR = "backups"
STAGING_SUBDIR = "staging"

CORE_INDEX_DB_TABLES = ("meta", "files", "chunks", "chunk_calls")
REQUIRED_INDEX_DB_TABLES = (
    "meta",
    "files",
    "chunks",
    "chunk_calls",
    "symbol_edges",
)
REQUIRED_INDEX_DB_INDEXES = (
    "idx_chunks_file",
    "idx_chunks_qualname",
    "idx_chunks_qualname_lower",
    "idx_chunk_calls_name",
    "idx_chunk_calls_chunk_id",
    "idx_symbol_edges_src",
    "idx_symbol_edges_dst",
    "idx_symbol_edges_kind",
)

REQUIRED_SESSION_DB_TABLES = (
    "schema_meta",
    "sessions",
    "branches",
    "turns",
    "compaction_archives",
)
REQUIRED_SESSION_DB_INDEXES = (
    "idx_turns_session_branch",
    "idx_turns_parent",
    "idx_sessions_updated",
    "idx_sessions_pinned_updated",
    "idx_sessions_branch",
    "idx_sessions_archived",
    "idx_compaction_archives_session",
)
REQUIRED_SESSION_DB_COLUMNS = {
    "sessions": (
        "session_id",
        "project_root",
        "title",
        "mode",
        "active_branch",
        "head_turn_id",
        "created_at",
        "updated_at",
        "metadata_json",
        "pinned",
        "archived",
        "git_branch",
        "pr_url",
    ),
}

# Capability booleans that default False: migration must never flip False -> True.
PERMISSION_CAPABILITY_BOOLS = frozenset({
    "allow_subagents",
    "auto_route_allow_hosted",
    "auto_resume_rate_limits",
    "allow_shell",
    "allow_write",
    "allow_serve",
    "allow_browser",
    "allow_screenshots",
    "allow_mcp",
    "mcp_codemode",
    "allow_fetch",
    "enable_web",
    "allow_lsp",
    "api_oracle_exec",
    "autofix_enabled",
    "shadow_tests",
    "allow_package_hooks",
    "allow_package_codemods",
    "daemon_auto_start",
    "remote_allow",
    "allow_image_gen",
    "auto_install_deps",
})

# Protective booleans that default True: migration must never flip True -> False.
SAFETY_GUARD_BOOLS = frozenset({
    "sandbox",
    "scrub_env",
    "redact_secrets",
    "remote_read_only",
    "wrap_observations",
})

# Legacy/renamed keys translated per-table before strict parsing.
RENAMED_SETTINGS: dict[str, str] = {
    # Legacy endpoint / profile / credential aliases
    "endpoint": "base_url",
    "url": "base_url",
    "server_url": "base_url",
    "api_base": "base_url",
    "lmstudio_url": "base_url",
    "model_name": "model",
    "model_id": "model",
    "api_key_var": "api_key_env",
    "key_env": "api_key_env",
    "keyring_ref": "api_key_keyring",
    "api_key_keychain": "api_key_keyring",
    "credential_ref": "api_key_ref",
    "credential_id": "api_key_ref",
    # Hardware / context aliases
    "vram": "vram_gb",
    "context_length": "context_tokens",
    "max_context": "context_tokens",
    "n_ctx": "context_tokens",
    # KV-cache / provider aliases (mirrors config.schema._ALIASES)
    "k_cache_type": "k_cache_quant",
    "v_cache_type": "v_cache_quant",
    "k_cache_quantization": "k_cache_quant",
    "v_cache_quantization": "v_cache_quant",
    "kv_cache_k_quant": "k_cache_quant",
    "kv_cache_v_quant": "v_cache_quant",
    "type": "provider",
    "server_type": "provider",
    "provider_type": "provider",
    # Reasoning / persona / routing aliases
    "no_thinking": "disable_thinking",
    "effort": "reasoning_effort",
    "max_effort": "max_effort_level",
    "allow_auto_route_hosted": "auto_route_allow_hosted",
    "auto_resume": "auto_resume_rate_limits",
    "persona": "default_persona",
}

_THINKING_LEVEL_WORDS = frozenset({
    "default", "auto", "off", "none", "on", "minimal", "low", "medium",
    "high", "max", "xhigh",
})


class MigrationError(RuntimeError):
    """Raised when migration or crash recovery fails, naming the affected artifact."""

    def __init__(self, message: str, *, artifact: str | None = None,
                 phase: str = "") -> None:
        self.artifact = artifact
        self.phase = phase
        super().__init__(message)


@dataclass
class ArtifactStatus:
    kind: str
    path: str | None
    format: str
    needs_migration: bool = False
    details: dict[str, Any] = field(default_factory=dict)


@dataclass
class WorkspaceDetection:
    root: str | None
    user_config: ArtifactStatus
    project_config: ArtifactStatus
    project_state_config: ArtifactStatus
    index: ArtifactStatus
    sessions: ArtifactStatus
    checkpoints: ArtifactStatus
    plans: ArtifactStatus
    backups: ArtifactStatus
    calibration_cards: ArtifactStatus
    pending_journal: dict[str, Any] | None = None


@dataclass
class MigrationResult:
    ok: bool
    changed: bool
    resumed_from_journal: bool = False
    migrated_artifacts: list[str] = field(default_factory=list)
    retired_artifacts: list[str] = field(default_factory=list)
    recalibration_needed: list[dict[str, Any]] = field(default_factory=list)
    backups: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    detection_before: WorkspaceDetection | None = None
    detection_after: WorkspaceDetection | None = None


# ---------------------------------------------------------------------------
# POSIX permissions, atomic I/O, and WAL-consistent SQLite backups
# ---------------------------------------------------------------------------

def _ensure_restricted_dir(path: Path) -> Path:
    """Create ``path`` (and missing parents) and restrict it to ``0o700`` on POSIX.

    Intermediate migration directories (``migrations/``, ``backups/``,
    ``staging/``) are restricted too, not only the leaf directory, so a
    ``mkdir(parents=True)`` can never leave a world-traversable parent behind.
    """
    p = Path(path)
    p.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        cur = p
        for _ in range(4):
            try:
                if cur == p or cur.name in (
                        MIGRATION_DIR, BACKUPS_SUBDIR, STAGING_SUBDIR):
                    os.chmod(cur, 0o700)
            except OSError:
                pass
            if cur.name == MIGRATION_DIR or cur.parent == cur:
                break
            cur = cur.parent
    return p


def _ensure_restricted_file(path: Path) -> Path:
    """Ensure ``path`` has ``0o600`` permissions on POSIX (no-op on symlinks/missing)."""
    p = Path(path)
    if os.name == "posix" and p.exists() and not p.is_symlink():
        try:
            os.chmod(p, 0o600)
        except OSError:
            pass
    return p


def _atomic_write_restricted(path: Path, data: bytes) -> None:
    """Atomically write ``data`` to ``path`` with ``0o700`` dir / ``0o600`` file."""
    p = Path(path)
    _ensure_restricted_dir(p.parent)
    fd, tmp_name = tempfile.mkstemp(
        prefix=p.name + ".",
        suffix=".pedacito-mig-tmp",
        dir=str(p.parent),
    )
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        _ensure_restricted_file(tmp)
        os.replace(tmp, p)
        _ensure_restricted_file(p)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _copy_file_restricted(src: Path, dst: Path) -> None:
    """Copy ``src`` to ``dst`` atomically with restricted ``0o700``/``0o600`` perms."""
    try:
        raw = Path(src).read_bytes()
    except OSError as exc:
        raise MigrationError(
            f"could not back up {src}: {exc}",
            artifact=str(src),
            phase="backup",
        ) from exc
    _atomic_write_restricted(dst, raw)


def _sha256_file(path: Path) -> str:
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return ""


def _sqlite_sidecars_remove(db_path: Path) -> None:
    """Remove ``-wal`` / ``-shm`` sidecars around a closed standalone SQLite file."""
    for suffix in ("-wal", "-shm"):
        sidecar = Path(str(db_path) + suffix)
        try:
            sidecar.unlink(missing_ok=True)
        except OSError:
            pass


def _sqlite_wal_backup(src_db: Path, dst_db: Path) -> None:
    """Create a WAL-consistent single-file SQLite backup via ``sqlite3.Connection.backup()``."""
    src_path = Path(src_db)
    dst_path = Path(dst_db)
    _ensure_restricted_dir(dst_path.parent)
    fd, tmp_name = tempfile.mkstemp(
        prefix=dst_path.name + ".",
        suffix=".sqlite-bak-tmp",
        dir=str(dst_path.parent),
    )
    os.close(fd)
    tmp = Path(tmp_name)
    _ensure_restricted_file(tmp)
    src_conn: sqlite3.Connection | None = None
    dst_conn: sqlite3.Connection | None = None
    try:
        src_conn = sqlite3.connect(str(src_path), timeout=5.0)
        src_conn.execute("PRAGMA busy_timeout=5000")
        # Probe schema first so a non-SQLite / 0-byte corrupt file fails cleanly.
        chk = src_conn.execute("PRAGMA quick_check").fetchone()
        if not chk or str(chk[0]).lower() != "ok":
            raise sqlite3.DatabaseError(f"quick_check failed: {chk!r}")
        dst_conn = sqlite3.connect(str(tmp))
        src_conn.backup(dst_conn)
        dst_conn.commit()
    except sqlite3.Error as exc:
        if dst_conn is not None:
            try:
                dst_conn.close()
            except sqlite3.Error:
                pass
            dst_conn = None
        if src_conn is not None:
            try:
                src_conn.close()
            except sqlite3.Error:
                pass
            src_conn = None
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        _sqlite_sidecars_remove(tmp)
        raise MigrationError(
            f"WAL-consistent SQLite backup failed for {src_path}: {exc}",
            artifact=str(src_path),
            phase="backup",
        ) from exc
    finally:
        if dst_conn is not None:
            try:
                dst_conn.close()
            except sqlite3.Error:
                pass
        if src_conn is not None:
            try:
                src_conn.close()
            except sqlite3.Error:
                pass
    _sqlite_sidecars_remove(tmp)
    _ensure_restricted_file(tmp)
    os.replace(tmp, dst_path)
    _ensure_restricted_file(dst_path)


@functools.lru_cache(maxsize=1)
def _fts5_supported() -> bool:
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE VIRTUAL TABLE _t USING fts5(x)")
        return True
    except sqlite3.OperationalError:
        return False
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Journal helpers (crash-recoverable, idempotent state machine)
# ---------------------------------------------------------------------------

def _migration_dir_for_root(root: Path) -> Path:
    return Path(root).resolve() / ".pedacito" / MIGRATION_DIR


def _migration_dir_for_user(user_dir: Path) -> Path:
    return Path(user_dir).resolve() / MIGRATION_DIR


def _read_journal(mig_dir: Path) -> dict[str, Any] | None:
    jp = mig_dir / JOURNAL_FILE
    if not jp.is_file():
        return None
    try:
        data = json.loads(jp.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return {"status": "corrupt", "path": str(jp)}


def _write_journal(mig_dir: Path, payload: dict[str, Any]) -> Path:
    _ensure_restricted_dir(mig_dir)
    payload = dict(payload)
    payload["schema_version"] = JOURNAL_SCHEMA_VERSION
    payload["updated_at"] = time.time()
    jp = mig_dir / JOURNAL_FILE
    _atomic_write_restricted(
        jp,
        (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8"),
    )
    return jp


# ---------------------------------------------------------------------------
# Artifact-independent format detection
# ---------------------------------------------------------------------------

def _schema_info():
    from .config import schema as _schema
    return _schema


def _find_legacy_keys_in_table(table: dict[str, Any]) -> list[str]:
    found: list[str] = []
    for k in table:
        if k in RENAMED_SETTINGS:
            found.append(str(k))
    return found


def detect_config_format(path: Path | None) -> ArtifactStatus:
    """Detect the actual format of one TOML config file independently of version."""
    if path is None:
        return ArtifactStatus(kind="config", path=None, format="missing",
                              needs_migration=False)
    p = Path(path)
    if not p.exists():
        return ArtifactStatus(kind="config", path=str(p), format="missing",
                              needs_migration=False)
    try:
        raw_bytes = p.read_bytes()
    except OSError as exc:
        return ArtifactStatus(kind="config", path=str(p), format="unreadable",
                              needs_migration=False, details={"error": str(exc)})
    if not raw_bytes.strip():
        return ArtifactStatus(kind="config", path=str(p), format="empty",
                              needs_migration=False)
    if raw_bytes.startswith((b"\xff\xfe", b"\xfe\xff")) or b"\x00" in raw_bytes[:256]:
        return ArtifactStatus(kind="config", path=str(p), format="utf16_invalid",
                              needs_migration=False)
    if raw_bytes.startswith(b"\xef\xbb\xbf"):
        raw_bytes = raw_bytes[3:]
    try:
        text = raw_bytes.decode("utf-8")
        data = tomllib.loads(text)
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        return ArtifactStatus(kind="config", path=str(p), format="toml_invalid",
                              needs_migration=False, details={"error": str(exc)})

    schema = _schema_info()
    legacy_keys = _find_legacy_keys_in_table(data)
    retired_keys: list[str] = [k for k in data if k in schema.RETIRED_FIELDS]
    sections_present: list[str] = []
    profiles_present: list[str] = []
    modern_signals: list[str] = []

    if "lmstudio" in data:
        legacy_keys.append("[lmstudio]")
    if "disable_thinking" in data and "thinking_level" not in data:
        legacy_keys.append("disable_thinking")
    if "picard_mode" in data and "persona_pack" not in data:
        legacy_keys.append("picard_mode")
    for k in ("credentials", "api_key_ref", "thinking_level", "persona_pack",
              "auto_micro_calibrate", "billing_mode"):
        if k in data:
            modern_signals.append(k)

    for key, val in data.items():
        if key == schema.PROFILE_SECTION and isinstance(val, dict):
            for pname, pbody in val.items():
                profiles_present.append(str(pname))
                if isinstance(pbody, dict):
                    legacy_keys.extend(
                        f"profiles.{pname}.{lk}"
                        for lk in _find_legacy_keys_in_table(pbody)
                    )
                    if "disable_thinking" in pbody and "thinking_level" not in pbody:
                        legacy_keys.append(f"profiles.{pname}.disable_thinking")
                    if "picard_mode" in pbody and "persona_pack" not in pbody:
                        legacy_keys.append(f"profiles.{pname}.picard_mode")
                    retired_keys.extend(
                        f"profiles.{pname}.{rk}"
                        for rk in pbody if rk in schema.RETIRED_FIELDS
                    )
                    for mk in ("api_key_ref", "thinking_level", "persona_pack"):
                        if mk in pbody:
                            modern_signals.append(f"profiles.{pname}.{mk}")
        elif isinstance(val, dict) and key in schema._SECTIONS:
            sections_present.append(str(key))
            legacy_keys.extend(
                f"{key}.{lk}" for lk in _find_legacy_keys_in_table(val)
            )
            if "disable_thinking" in val and "thinking_level" not in val:
                legacy_keys.append(f"{key}.disable_thinking")
            if "picard_mode" in val and "persona_pack" not in val:
                legacy_keys.append(f"{key}.picard_mode")
            retired_keys.extend(
                f"{key}.{rk}" for rk in val if rk in schema.RETIRED_FIELDS
            )
            for mk in ("api_key_ref", "thinking_level", "persona_pack"):
                if mk in val:
                    modern_signals.append(f"{key}.{mk}")

    if legacy_keys or retired_keys:
        fmt = "legacy_toml"
    elif modern_signals:
        fmt = "modern_toml"
    else:
        fmt = "toml"

    return ArtifactStatus(
        kind="config",
        path=str(p),
        format=fmt,
        needs_migration=bool(legacy_keys),
        details={
            "legacy_keys": sorted(set(legacy_keys)),
            "retired_keys": sorted(set(retired_keys)),
            "sections": sorted(sections_present),
            "profiles": sorted(profiles_present),
            "credentials_count": len(data.get("credentials") or {})
            if isinstance(data.get("credentials"), dict) else 0,
            "modern_signals": sorted(set(modern_signals)),
        },
    )


def detect_project_state_config(root: Path) -> ArtifactStatus:
    """Detect ``<root>/.pedacito/config.json``."""
    p = Path(root) / ".pedacito" / "config.json"
    if not p.exists():
        return ArtifactStatus(kind="project_state_config", path=str(p),
                              format="missing", needs_migration=False)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return ArtifactStatus(kind="project_state_config", path=str(p),
                                  format="invalid", needs_migration=False)
        return ArtifactStatus(kind="project_state_config", path=str(p),
                              format="json", needs_migration=False,
                              details={"keys": sorted(data.keys())})
    except (OSError, ValueError) as exc:
        return ArtifactStatus(kind="project_state_config", path=str(p),
                              format="corrupt", needs_migration=False,
                              details={"error": str(exc)})


def _inspect_sqlite_readonly(db_path: Path) -> tuple[sqlite3.Connection | None, str | None]:
    """Open ``db_path`` read-only without dirtying bytes or creating a WAL."""
    p = Path(db_path)
    if not p.is_file():
        return None, "missing"
    try:
        if p.stat().st_size == 0:
            return None, "zero-byte file"
    except OSError as exc:
        return None, str(exc)
    uri = p.resolve().as_uri()
    conn = None
    try:
        conn = sqlite3.connect(uri + "?mode=ro", uri=True, check_same_thread=False)
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA query_only=ON")
        conn.execute("PRAGMA schema_version").fetchone()
        return conn, None
    except sqlite3.OperationalError:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass
        try:
            conn = sqlite3.connect(uri + "?immutable=1", uri=True,
                                   check_same_thread=False)
            conn.execute("PRAGMA query_only=ON")
            conn.execute("PRAGMA schema_version").fetchone()
            return conn, None
        except sqlite3.Error as exc:
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
            return None, str(exc)
    except sqlite3.Error as exc:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass
        return None, str(exc)


def _probe_sqlite_index_details(
    db_path: Path,
    *,
    quick_check: bool = True,
) -> tuple[bool, dict[str, Any]]:
    """Inspect ``index.db`` read-only, verifying tables, indexes, and FTS5."""
    conn, err = _inspect_sqlite_readonly(db_path)
    if conn is None:
        return False, {"error": err or "unreadable"}
    try:
        if quick_check:
            qc = conn.execute("PRAGMA quick_check").fetchone()
            if not qc or str(qc[0]).lower() != "ok":
                return False, {"error": f"quick_check={qc!r}"}
        rows = conn.execute(
            "SELECT type, name FROM sqlite_master WHERE type IN ('table', 'view', 'index')"
        ).fetchall()
        tables = {str(r[1]) for r in rows if r[0] in ("table", "view")}
        indexes = {str(r[1]) for r in rows if r[0] == "index"}
        missing_core = [t for t in CORE_INDEX_DB_TABLES if t not in tables]
        missing_tables = [t for t in REQUIRED_INDEX_DB_TABLES if t not in tables]
        missing_indexes = [i for i in REQUIRED_INDEX_DB_INDEXES if i not in indexes]
        if missing_core:
            return False, {
                "error": f"missing tables: {', '.join(missing_core)}",
                "tables": sorted(tables),
                "indexes": sorted(indexes),
            }
        schema_row = conn.execute(
            "SELECT value FROM meta WHERE key = 'schema_version'"
        ).fetchone()
        schema_ver = int(schema_row[0]) if schema_row else 0
        user_ver = int(conn.execute("PRAGMA user_version").fetchone()[0] or 0)
        has_fts = "chunks_fts" in tables
        from . import index_store

        if not quick_check:
            needs_fts = _fts5_supported() and not has_fts
            needs_upgrade = bool(
                missing_tables
                or missing_indexes
                or schema_ver < index_store.INDEX_DB_SCHEMA_VERSION
                or user_ver < index_store.INDEX_DB_USER_VERSION
                or needs_fts
            )
            return True, {
                "schema_version": schema_ver,
                "user_version": user_ver,
                "missing_tables": missing_tables,
                "missing_indexes": missing_indexes,
                "has_fts": has_fts,
                "needs_fts": needs_fts,
                "needs_upgrade": needs_upgrade,
                "quick_check_skipped": True,
            }

        file_count = int(conn.execute("SELECT COUNT(*) FROM files").fetchone()[0])
        chunk_count = int(conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0])
        fts_count = 0
        fts_usable = False
        if has_fts:
            try:
                fts_count = int(
                    conn.execute("SELECT COUNT(*) FROM chunks_fts").fetchone()[0]
                )
                fts_usable = True
            except sqlite3.Error:
                fts_usable = False
        needs_fts = _fts5_supported() and (
            not fts_usable or (chunk_count > 0 and fts_count < chunk_count)
        )
        needs_upgrade = bool(
            missing_tables
            or missing_indexes
            or schema_ver < index_store.INDEX_DB_SCHEMA_VERSION
            or user_ver < index_store.INDEX_DB_USER_VERSION
            or needs_fts
        )
        return True, {
            "schema_version": schema_ver,
            "user_version": user_ver,
            "file_count": file_count,
            "chunk_count": chunk_count,
            "missing_tables": missing_tables,
            "missing_indexes": missing_indexes,
            "has_fts": fts_usable,
            "fts_count": fts_count,
            "needs_fts": needs_fts,
            "needs_upgrade": needs_upgrade,
        }
    except (sqlite3.Error, ValueError, TypeError) as exc:
        return False, {"error": str(exc)}
    finally:
        conn.close()


def detect_index_format(root: Path, *, quick_check: bool = True) -> ArtifactStatus:
    """Detect project index format independently (JSON-era, SQLite-era, mixed, missing)."""
    ped_dir = Path(root) / ".pedacito"
    json_path = ped_dir / "index.json"
    db_path = ped_dir / "index.db"
    has_json = json_path.exists()
    has_db = db_path.exists()

    if not has_json and not has_db:
        return ArtifactStatus(kind="index", path=str(db_path), format="missing",
                              needs_migration=False)

    json_details: dict[str, Any] = {}
    json_valid = False
    if has_json:
        try:
            payload = json.loads(json_path.read_text(encoding="utf-8"))
            if isinstance(payload, dict):
                json_valid = True
                json_details = {
                    "version": payload.get("version"),
                    "files": len(payload.get("file_hashes") or {}),
                    "chunks": len(payload.get("chunks") or []),
                }
            else:
                json_details = {"error": "index.json is not a JSON object"}
        except (OSError, ValueError) as exc:
            json_details = {"error": str(exc)}

    if has_json and not has_db:
        return ArtifactStatus(
            kind="index",
            path=str(json_path),
            format="json_only" if json_valid else "json_corrupt",
            needs_migration=True,
            details={"json": json_details, "json_path": str(json_path)},
        )

    db_valid, db_details = _probe_sqlite_index_details(db_path, quick_check=quick_check)
    if has_json and has_db:
        return ArtifactStatus(
            kind="index",
            path=str(db_path),
            format="mixed",
            needs_migration=True,
            details={
                "json": json_details,
                "json_valid": json_valid,
                "json_path": str(json_path),
                "db_valid": db_valid,
                "db": db_details,
            },
        )

    if not db_valid:
        return ArtifactStatus(
            kind="index",
            path=str(db_path),
            format="sqlite_corrupt",
            needs_migration=True,
            details={"db": db_details},
        )

    needs_upgrade = bool(db_details.get("needs_upgrade"))
    return ArtifactStatus(
        kind="index",
        path=str(db_path),
        format="sqlite_needs_upgrade" if needs_upgrade else "sqlite",
        needs_migration=needs_upgrade,
        details={"db": db_details},
    )


def _probe_sqlite_sessions_details(
    db_path: Path,
    *,
    quick_check: bool = True,
) -> tuple[bool, dict[str, Any]]:
    conn, err = _inspect_sqlite_readonly(db_path)
    if conn is None:
        return False, {"error": err or "unreadable"}
    try:
        if quick_check:
            qc = conn.execute("PRAGMA quick_check").fetchone()
            if not qc or str(qc[0]).lower() != "ok":
                return False, {"error": f"quick_check={qc!r}"}
        rows = conn.execute(
            "SELECT type, name FROM sqlite_master WHERE type IN ('table', 'view', 'index')"
        ).fetchall()
        tables = {str(r[1]) for r in rows if r[0] in ("table", "view")}
        indexes = {str(r[1]) for r in rows if r[0] == "index"}
        for core_tbl in ("schema_meta", "sessions", "branches", "turns"):
            if core_tbl not in tables:
                return False, {"error": f"missing core table {core_tbl}"}
        cols = {
            str(r[1])
            for r in conn.execute("PRAGMA table_info(sessions)").fetchall()
        }
        missing_cols = [
            c for c in REQUIRED_SESSION_DB_COLUMNS["sessions"] if c not in cols
        ]
        missing_tables = [t for t in REQUIRED_SESSION_DB_TABLES if t not in tables]
        missing_indexes = [
            i for i in REQUIRED_SESSION_DB_INDEXES if i not in indexes
        ]
        row = conn.execute(
            "SELECT value FROM schema_meta WHERE key = 'schema_version'"
        ).fetchone()
        schema_ver = int(row[0]) if row else 0
        user_ver = int(conn.execute("PRAGMA user_version").fetchone()[0] or 0)
        has_fts = "turns_fts" in tables
        from . import session_store

        if not quick_check:
            needs_fts = _fts5_supported() and not has_fts
            needs_upgrade = bool(
                missing_cols
                or missing_tables
                or missing_indexes
                or schema_ver < session_store.SCHEMA_VERSION
                or user_ver < session_store.USER_VERSION
                or needs_fts
            )
            return True, {
                "schema_version": schema_ver,
                "user_version": user_ver,
                "missing_columns": missing_cols,
                "missing_tables": missing_tables,
                "missing_indexes": missing_indexes,
                "has_fts": has_fts,
                "needs_fts": needs_fts,
                "needs_upgrade": needs_upgrade,
                "quick_check_skipped": True,
            }

        sessions_count = int(
            conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
        )
        turns_count = int(
            conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0]
        )
        fts_count = 0
        fts_usable = False
        if has_fts:
            try:
                fts_count = int(
                    conn.execute("SELECT COUNT(*) FROM turns_fts").fetchone()[0]
                )
                fts_usable = True
            except sqlite3.Error:
                fts_usable = False
        needs_fts = _fts5_supported() and (
            not fts_usable or (turns_count > 0 and fts_count < turns_count)
        )
        needs_upgrade = bool(
            missing_cols
            or missing_tables
            or missing_indexes
            or schema_ver < session_store.SCHEMA_VERSION
            or user_ver < session_store.USER_VERSION
            or needs_fts
        )
        return True, {
            "schema_version": schema_ver,
            "user_version": user_ver,
            "sessions_count": sessions_count,
            "turns_count": turns_count,
            "missing_columns": missing_cols,
            "missing_tables": missing_tables,
            "missing_indexes": missing_indexes,
            "has_fts": fts_usable,
            "needs_fts": needs_fts,
            "needs_upgrade": needs_upgrade,
        }
    except (sqlite3.Error, ValueError, TypeError) as exc:
        return False, {"error": str(exc)}
    finally:
        conn.close()


def detect_sessions_format(root: Path | None, *,
                           user_state_dir: Path | None = None,
                           quick_check: bool = True) -> ArtifactStatus:
    """Detect project (or global) session history format independently."""
    if root is None:
        if user_state_dir is None:
            from . import config as config_mod
            user_state_dir = Path(config_mod.USER_STATE_DIR)
        base = Path(user_state_dir) / "sessions" / "global"
        db_path = base / "sessions.db"
        md_dir = base
    else:
        ped = Path(root) / ".pedacito"
        db_path = ped / "sessions.db"
        md_dir = ped / "sessions"

    md_files = (
        sorted(p.name for p in md_dir.glob("*.md") if p.is_file())
        if md_dir.is_dir() else []
    )
    has_db = db_path.exists()

    if not has_db and not md_files:
        return ArtifactStatus(kind="sessions", path=str(db_path),
                              format="missing", needs_migration=False)
    if not has_db and md_files:
        return ArtifactStatus(
            kind="sessions",
            path=str(md_dir),
            format="markdown_only",
            needs_migration=False,
            details={"markdown_count": len(md_files), "markdown_files": md_files[:20]},
        )

    db_valid, db_details = _probe_sqlite_sessions_details(db_path, quick_check=quick_check)
    if not db_valid:
        return ArtifactStatus(
            kind="sessions",
            path=str(db_path),
            format="sqlite_corrupt",
            needs_migration=True,
            details={"db": db_details, "markdown_count": len(md_files)},
        )
    needs_upgrade = bool(db_details.get("needs_upgrade"))
    if md_files:
        fmt = "mixed" if not needs_upgrade else "sqlite_needs_upgrade"
    else:
        fmt = "sqlite_needs_upgrade" if needs_upgrade else "sqlite"
    return ArtifactStatus(
        kind="sessions",
        path=str(db_path),
        format=fmt,
        needs_migration=needs_upgrade,
        details={"db": db_details, "markdown_count": len(md_files)},
    )


def detect_checkpoints_format(root: Path) -> ArtifactStatus:
    """Detect time-travel DAG checkpoints and legacy conversation checkpoints."""
    ckpt_dir = Path(root) / ".pedacito" / "checkpoints"
    if not ckpt_dir.is_dir():
        return ArtifactStatus(kind="checkpoints", path=str(ckpt_dir),
                              format="missing", needs_migration=False)
    dag_index = ckpt_dir / "index.json"
    legacy_files = sorted(
        p.name for p in ckpt_dir.glob("*.json")
        if p.is_file() and p.name != "index.json"
    )
    has_dag = dag_index.is_file()
    dag_details: dict[str, Any] = {}
    dag_corrupt = False
    if has_dag:
        try:
            data = json.loads(dag_index.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                dag_details = {
                    "version": data.get("version"),
                    "head": data.get("head"),
                    "entries": len(data.get("entries") or data.get("checkpoints") or []),
                }
            else:
                dag_corrupt = True
        except (OSError, ValueError) as exc:
            dag_corrupt = True
            dag_details = {"error": str(exc)}

    if dag_corrupt:
        fmt = "corrupt"
    elif has_dag and legacy_files:
        fmt = "mixed"
    elif has_dag:
        fmt = "dag_v1"
    elif legacy_files:
        fmt = "legacy_conversation_only"
    else:
        fmt = "empty"
    return ArtifactStatus(
        kind="checkpoints",
        path=str(ckpt_dir),
        format=fmt,
        needs_migration=False,
        details={
            "dag": dag_details,
            "legacy_count": len(legacy_files),
            "has_snapshots": (ckpt_dir / "snapshots").is_dir(),
            "has_manifests": (ckpt_dir / "manifests").is_dir(),
        },
    )


def detect_plans_format(root: Path, plan_file: str = "PLAN.md") -> ArtifactStatus:
    """Detect user-authored plans (``PLAN.md`` and ``.pedacito/plans/``)."""
    r = Path(root)
    active = r / (plan_file or "PLAN.md")
    plans_dir = r / ".pedacito" / "plans"
    archive_dir = plans_dir / "archive"
    has_active = active.is_file()
    saved_plans = (
        sorted(p.name for p in plans_dir.glob("*.md") if p.is_file())
        if plans_dir.is_dir() else []
    )
    archived = (
        sorted(p.name for p in archive_dir.glob("*.md") if p.is_file())
        if archive_dir.is_dir() else []
    )
    if has_active and (saved_plans or archived):
        fmt = "active_and_archived"
    elif has_active:
        fmt = "active_plan"
    elif saved_plans or archived:
        fmt = "archived_plans"
    else:
        fmt = "missing"
    return ArtifactStatus(
        kind="plans",
        path=str(active if has_active else plans_dir),
        format=fmt,
        needs_migration=False,
        details={
            "active_plan": str(active) if has_active else None,
            "saved_plans": saved_plans,
            "archived_plans": archived,
        },
    )


def detect_backups_format(root: Path) -> ArtifactStatus:
    """Detect pre-edit backup snapshots under ``.pedacito/backups/``."""
    bdir = Path(root) / ".pedacito" / "backups"
    if not bdir.is_dir():
        return ArtifactStatus(kind="backups", path=str(bdir),
                              format="missing", needs_migration=False)
    stamps = sorted(p.name for p in bdir.iterdir() if p.is_dir())
    return ArtifactStatus(
        kind="backups",
        path=str(bdir),
        format="present" if stamps else "empty",
        needs_migration=False,
        details={"backup_sets": len(stamps), "stamps": stamps[-10:]},
    )


def _assess_calibration_card(key: str, card: Any) -> tuple[bool, str | None, bool]:
    """Return ``(compatible, recalibration_reason, expired)`` for one card entry."""
    from . import modelcard
    if not isinstance(card, dict):
        return False, "card entry is not an object", False
    ver = card.get("version")
    if ver != modelcard.CARD_VERSION:
        return False, f"incompatible card version {ver!r} (expected {modelcard.CARD_VERSION})", False
    measured = card.get("measured")
    choices = card.get("choices")
    if not isinstance(measured, dict) or not isinstance(choices, dict):
        return False, "missing measured or choices section", False
    if modelcard._card_missing_temperatures(card):
        return False, "local text card missing calibrated temperatures", False
    if card.get("_fingerprint_drift"):
        return False, "served model fingerprint changed", False
    ts = card.get("ts")
    expired = False
    if ts:
        try:
            age_days = (time.time() - float(ts)) / 86400.0
            expired = age_days > modelcard.CARD_TTL_DAYS
        except (TypeError, ValueError):
            return False, "invalid calibration timestamp", False
    return True, None, expired


def detect_calibration_cards_format(cards_path: Path | None = None) -> ArtifactStatus:
    """Detect ``model_cards.json`` format and any incompatible/expired cards."""
    if cards_path is None:
        from . import modelcard
        cards_path = modelcard._path()
    p = Path(cards_path)
    if not p.exists():
        return ArtifactStatus(kind="calibration_cards", path=str(p),
                              format="missing", needs_migration=False)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return ArtifactStatus(
            kind="calibration_cards",
            path=str(p),
            format="corrupt",
            needs_migration=True,
            details={"error": str(exc)},
        )
    if not isinstance(data, dict):
        return ArtifactStatus(
            kind="calibration_cards",
            path=str(p),
            format="corrupt",
            needs_migration=True,
            details={"error": "model_cards.json root must be a JSON object"},
        )
    incompatible: list[dict[str, Any]] = []
    expired_keys: list[str] = []
    valid_count = 0
    for key, card in data.items():
        ok, reason, expired = _assess_calibration_card(str(key), card)
        if not ok:
            incompatible.append({
                "key": str(key),
                "model": card.get("model", "") if isinstance(card, dict) else "",
                "version": card.get("version") if isinstance(card, dict) else None,
                "reason": reason or "incompatible card",
                "flagged": bool(isinstance(card, dict) and card.get("_needs_recalibrate")),
            })
        else:
            valid_count += 1
            if expired:
                expired_keys.append(str(key))
    needs_flagging = any(not item["flagged"] for item in incompatible)
    fmt = "needs_recalibration" if incompatible else "json_v2"
    return ArtifactStatus(
        kind="calibration_cards",
        path=str(p),
        format=fmt,
        needs_migration=needs_flagging,
        details={
            "total_cards": len(data),
            "valid_cards": valid_count,
            "incompatible_cards": incompatible,
            "expired_cards": expired_keys,
        },
    )


def detect_workspace_artifacts(
    root: Path | None = None,
    *,
    user_config: Path | None = None,
    cards_path: Path | None = None,
    plan_file: str = "PLAN.md",
    quick_check: bool = True,
) -> WorkspaceDetection:
    """Detect every user- and project-level artifact's actual format independently."""
    from . import config as config_mod
    from .config import paths as cfg_paths

    u_cfg = Path(user_config) if user_config is not None else Path(config_mod.USER_CONFIG)
    user_status = detect_config_format(u_cfg)
    user_status.kind = "user_config"

    if cards_path is None:
        cards_path = u_cfg.parent / "model_cards.json"
    cards_status = detect_calibration_cards_format(cards_path)

    if root is None:
        empty_proj = ArtifactStatus(kind="project_config", path=None, format="missing")
        empty_state = ArtifactStatus(kind="project_state_config", path=None, format="missing")
        empty_idx = ArtifactStatus(kind="index", path=None, format="missing")
        empty_ckpt = ArtifactStatus(kind="checkpoints", path=None, format="missing")
        empty_plan = ArtifactStatus(kind="plans", path=None, format="missing")
        empty_bak = ArtifactStatus(kind="backups", path=None, format="missing")
        sess_status = detect_sessions_format(
            None, user_state_dir=config_mod.USER_STATE_DIR, quick_check=quick_check
        )
        user_journal = _read_journal(_migration_dir_for_user(u_cfg.parent))
        pending = (
            user_journal
            if user_journal and user_journal.get("status") not in ("committed", "rolled_back")
            else None
        )
        return WorkspaceDetection(
            root=None,
            user_config=user_status,
            project_config=empty_proj,
            project_state_config=empty_state,
            index=empty_idx,
            sessions=sess_status,
            checkpoints=empty_ckpt,
            plans=empty_plan,
            backups=empty_bak,
            calibration_cards=cards_status,
            pending_journal=pending,
        )

    r = Path(root).resolve()
    proj_cfg_path = cfg_paths.find_project_config(r)
    proj_status = detect_config_format(proj_cfg_path)
    proj_status.kind = "project_config"

    proj_state_status = detect_project_state_config(r)
    idx_status = detect_index_format(r, quick_check=quick_check)
    sess_status = detect_sessions_format(r, quick_check=quick_check)
    ckpt_status = detect_checkpoints_format(r)
    plan_status = detect_plans_format(r, plan_file=plan_file)
    bak_status = detect_backups_format(r)

    journal = _read_journal(_migration_dir_for_root(r))
    pending = (
        journal
        if journal and journal.get("status") not in ("committed", "rolled_back")
        else None
    )

    return WorkspaceDetection(
        root=str(r),
        user_config=user_status,
        project_config=proj_status,
        project_state_config=proj_state_status,
        index=idx_status,
        sessions=sess_status,
        checkpoints=ckpt_status,
        plans=plan_status,
        backups=bak_status,
        calibration_cards=cards_status,
        pending_journal=pending,
    )


# ---------------------------------------------------------------------------
# Pre-parse settings migration & permission preservation
# ---------------------------------------------------------------------------

def _enforce_no_permission_relaxation(before: Any, after: Any,
                                      scope: str = "") -> None:
    """Guarantee settings migration never relaxes capability/sandbox booleans."""
    if not isinstance(before, dict) or not isinstance(after, dict):
        return
    for key in PERMISSION_CAPABILITY_BOOLS:
        # Resolve effective pre-migration boolean (including legacy alias names)
        prev_val = before.get(key)
        if prev_val is None and key == "auto_route_allow_hosted":
            prev_val = before.get("allow_auto_route_hosted")
        if prev_val is None and key == "auto_resume_rate_limits":
            prev_val = before.get("auto_resume")
        new_val = after.get(key)
        if new_val is True and prev_val is not True:
            raise MigrationError(
                f"migration refused to relax permission '{scope}{key}' from "
                f"{prev_val!r} to True",
                artifact=scope or key,
                phase="settings_migration",
            )
    for key in SAFETY_GUARD_BOOLS:
        prev_val = before.get(key)
        new_val = after.get(key)
        if new_val is False and prev_val is not False:
            raise MigrationError(
                f"migration refused to weaken guard '{scope}{key}' from "
                f"{prev_val!r} to False",
                artifact=scope or key,
                phase="settings_migration",
            )


def _migrate_scope_dict(
    scope: dict[str, Any],
    *,
    map_disable_thinking_to_level: bool = False,
    map_picard_to_persona: bool = False,
    preserve_unknown: bool = True,
) -> dict[str, Any]:
    """Migrate one TOML table (top-level, section, or profile) in-memory."""
    out: dict[str, Any] = {}
    deferred_renames: list[tuple[str, str, Any]] = []

    for raw_key, value in scope.items():
        key = str(raw_key)
        if key == "thinking" and isinstance(value, (bool, str)):
            deferred_renames.append(("thinking", "__thinking__", value))
            continue
        if key in RENAMED_SETTINGS:
            target = RENAMED_SETTINGS[key]
            deferred_renames.append((key, target, value))
            continue
        if isinstance(value, dict):
            out[key] = copy.deepcopy(value)
        elif isinstance(value, list):
            out[key] = copy.deepcopy(value)
        else:
            out[key] = value

    # Apply renames only where the canonical key was not explicitly set.
    for old_key, target, value in deferred_renames:
        if target == "__thinking__":
            if isinstance(value, bool):
                if "disable_thinking" not in out:
                    out["disable_thinking"] = not value
                if map_disable_thinking_to_level and "thinking_level" not in out:
                    out["thinking_level"] = "on" if value else "off"
            elif isinstance(value, str):
                norm = value.strip().lower()
                if norm in _THINKING_LEVEL_WORDS and "thinking_level" not in out:
                    out["thinking_level"] = norm
                elif preserve_unknown:
                    out[old_key] = value
            continue
        if target not in out:
            out[target] = copy.deepcopy(value)

    # Legacy `disable_thinking` stored as a string level (e.g. "off"/"low")
    dt = out.get("disable_thinking")
    if isinstance(dt, str):
        norm = dt.strip().lower()
        if norm in _THINKING_LEVEL_WORDS:
            out.setdefault("thinking_level", norm)
            out["disable_thinking"] = norm in ("off", "none")

    if map_disable_thinking_to_level:
        if out.get("disable_thinking") is True and "thinking_level" not in out:
            out["thinking_level"] = "off"

    if map_picard_to_persona:
        if out.get("picard_mode") is True and "persona_pack" not in out:
            out["persona_pack"] = "the_captain"

    _enforce_no_permission_relaxation(scope, out)
    return out


def migrate_raw_config_dict(
    raw: dict[str, Any],
    *,
    path: Path | None = None,
    map_disable_thinking_to_level: bool = False,
    map_picard_to_persona: bool = False,
) -> dict[str, Any]:
    """Migrate known legacy/renamed settings in a parsed TOML dict before strict parsing.

    Never discards unknown keys, retired keys, or credentials, and never relaxes
    capability or sandbox booleans. Preserves top-level vs section key ordering.
    """
    if not isinstance(raw, dict):
        return raw
    schema = _schema_info()
    top_scalars = {
        k: v for k, v in raw.items()
        if not (k == schema.PROFILE_SECTION and isinstance(v, dict))
        and not (isinstance(v, dict) and k in schema._SECTIONS)
    }
    migrated_top = _migrate_scope_dict(
        top_scalars,
        map_disable_thinking_to_level=map_disable_thinking_to_level,
        map_picard_to_persona=map_picard_to_persona,
    )

    out: dict[str, Any] = {}
    emitted_top: set[str] = set()

    for key, value in raw.items():
        if key == schema.PROFILE_SECTION and isinstance(value, dict):
            migrated_profiles: dict[str, Any] = {}
            for pname, pbody in value.items():
                if isinstance(pbody, dict):
                    migrated_profiles[pname] = _migrate_scope_dict(
                        pbody,
                        map_disable_thinking_to_level=map_disable_thinking_to_level,
                        map_picard_to_persona=map_picard_to_persona,
                    )
                else:
                    migrated_profiles[pname] = copy.deepcopy(pbody)
            out[key] = migrated_profiles
        elif isinstance(value, dict) and key in schema._SECTIONS:
            out[key] = _migrate_scope_dict(
                value,
                map_disable_thinking_to_level=map_disable_thinking_to_level,
                map_picard_to_persona=map_picard_to_persona,
            )
        elif key in RENAMED_SETTINGS:
            target = RENAMED_SETTINGS[key]
            if target in migrated_top and target not in emitted_top:
                out[target] = migrated_top[target]
                emitted_top.add(target)
        elif key == "thinking" and isinstance(value, (bool, str)):
            for tk in ("disable_thinking", "thinking_level", "thinking"):
                if tk in migrated_top and tk not in emitted_top:
                    out[tk] = migrated_top[tk]
                    emitted_top.add(tk)
        elif key in migrated_top and key not in emitted_top:
            out[key] = migrated_top[key]
            emitted_top.add(key)

    for key, value in migrated_top.items():
        if key not in emitted_top:
            out[key] = value
            emitted_top.add(key)

    _enforce_no_permission_relaxation(raw, out, scope=f"{path}:" if path else "")
    return out


def migrate_settings_dict(
    raw: dict[str, Any],
    *,
    apply_defaults: bool = False,
    preserve_unknown: bool = True,
) -> dict[str, Any]:
    """Migrate a settings dict with full alias conversion and safe defaults.

    - Converts ``disable_thinking = true`` -> ``thinking_level = "off"`` (when
      ``thinking_level`` is unset) while keeping ``disable_thinking`` intact.
    - Converts ``picard_mode = true`` -> ``persona_pack = "the_captain"`` (when
      ``persona_pack`` is unset) while keeping ``picard_mode`` intact.
    - Migrates legacy endpoint/profile/credential keys before strict validation.
    - Preserves all unknown user keys/sections when ``preserve_unknown=True``.
    - Optionally fills absent known settings with safe ``Config()`` defaults.
    - Enforces zero permission relaxation across every scope.
    """
    migrated = migrate_raw_config_dict(
        raw,
        map_disable_thinking_to_level=True,
        map_picard_to_persona=True,
    )
    if not preserve_unknown:
        schema = _schema_info()
        allowed = (
            set(schema._FIELDS)
            | set(schema._SECTIONS)
            | set(schema.RETIRED_FIELDS)
            | set(schema._RUNTIME_ONLY_FIELDS)
            | {schema.PROFILE_SECTION}
        )
        migrated = {k: v for k, v in migrated.items() if k in allowed}

    if apply_defaults:
        schema = _schema_info()
        defaults = schema.Config()
        # Collect keys already set in top-level or any known section
        present: set[str] = set(migrated.keys())
        for sec in schema._SECTIONS:
            body = migrated.get(sec)
            if isinstance(body, dict):
                present.update(body.keys())
        for fname in schema._FIELDS:
            if fname not in present:
                val = getattr(defaults, fname)
                if isinstance(val, tuple):
                    val = list(val)
                elif isinstance(val, dict):
                    val = dict(val)
                elif isinstance(val, list):
                    val = list(val)
                migrated[fname] = val
        _enforce_no_permission_relaxation(raw, migrated)
    return migrated


# ---------------------------------------------------------------------------
# Calibration cards migration (flag incompatible cards, never delete)
# ---------------------------------------------------------------------------

def migrate_calibration_cards(
    cards_path: Path | None = None,
    *,
    backup_dir: Path | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Inspect ``model_cards.json`` and flag incompatible cards for recalibration.

    Never crashes on unknown card versions and never deletes existing cards or
    unknown user fields.
    """
    if cards_path is None:
        from . import modelcard
        cards_path = modelcard._path()
    p = Path(cards_path)
    if not p.exists():
        return {"changed": False, "recalibration_needed": [], "preserved": 0, "backup": None}

    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        backup_written = None
        if not dry_run:
            bdir = backup_dir or (_migration_dir_for_user(p.parent) / BACKUPS_SUBDIR / "cards_corrupt")
            _ensure_restricted_dir(bdir)
            bak = bdir / p.name
            _copy_file_restricted(p, bak)
            backup_written = str(bak)
        raise MigrationError(
            f"calibration cards file is unreadable/corrupt: {p} ({exc})"
            + (f"; backup saved at {backup_written}" if backup_written else ""),
            artifact=str(p),
            phase="calibration_cards",
        ) from exc

    if not isinstance(data, dict):
        raise MigrationError(
            f"calibration cards file must contain a JSON object: {p}",
            artifact=str(p),
            phase="calibration_cards",
        )

    out = copy.deepcopy(data)
    recalibration_needed: list[dict[str, Any]] = []
    changed = False

    for key, card in out.items():
        ok, reason, expired = _assess_calibration_card(str(key), card)
        if not ok:
            rec = {
                "key": str(key),
                "model": card.get("model", "") if isinstance(card, dict) else "",
                "version": card.get("version") if isinstance(card, dict) else None,
                "reason": reason or "incompatible card",
                "expired": expired,
            }
            recalibration_needed.append(rec)
            if isinstance(card, dict):
                if card.get("_needs_recalibrate") is not True:
                    card["_needs_recalibrate"] = True
                    changed = True
                if card.get("_recalibration_reason") != rec["reason"]:
                    card["_recalibration_reason"] = rec["reason"]
                    changed = True
                if card.get("calibrated_stale") is not True:
                    card["calibrated_stale"] = True
                    changed = True

    backup_path: str | None = None
    if changed and not dry_run:
        bdir = backup_dir or (
            _migration_dir_for_user(p.parent)
            / BACKUPS_SUBDIR
            / f"mig_{uuid.uuid4().hex[:12]}"
        )
        _ensure_restricted_dir(bdir)
        bak = bdir / p.name
        _copy_file_restricted(p, bak)
        backup_path = str(bak)
        _atomic_write_restricted(
            p, (json.dumps(out, indent=1, ensure_ascii=False) + "\n").encode("utf-8")
        )

    return {
        "changed": changed,
        "recalibration_needed": recalibration_needed,
        "preserved": len(out),
        "backup": backup_path,
    }


# ---------------------------------------------------------------------------
# SQLite validation & index/sessions builders
# ---------------------------------------------------------------------------

def validate_sqlite_index(db_path: Path, *, check_fts: bool = True) -> dict[str, Any]:
    """Validate that ``db_path`` is a healthy, schema-complete SQLite index."""
    ok, details = _probe_sqlite_index_details(Path(db_path))
    if not ok:
        raise MigrationError(
            f"SQLite index validation failed for {db_path}: "
            f"{details.get('error', 'unknown error')}",
            artifact=str(db_path),
            phase="validate_index",
        )
    missing_tbls = details.get("missing_tables") or []
    if missing_tbls:
        raise MigrationError(
            f"SQLite index validation failed for {db_path}: "
            f"missing required table(s): {', '.join(missing_tbls)}",
            artifact=str(db_path),
            phase="validate_index",
        )
    missing_idx = details.get("missing_indexes") or []
    if missing_idx:
        raise MigrationError(
            f"SQLite index validation failed for {db_path}: "
            f"missing required index(es): {', '.join(missing_idx)}",
            artifact=str(db_path),
            phase="validate_index",
        )
    if check_fts and _fts5_supported() and not details.get("has_fts"):
        raise MigrationError(
            f"SQLite index validation failed for {db_path}: "
            "missing chunks_fts table",
            artifact=str(db_path),
            phase="validate_index",
        )
    return {"ok": True, **details}


def validate_sqlite_sessions(db_path: Path) -> dict[str, Any]:
    """Validate that ``db_path`` is a healthy, schema-complete sessions DB."""
    ok, details = _probe_sqlite_sessions_details(Path(db_path))
    if not ok:
        raise MigrationError(
            f"SQLite sessions validation failed for {db_path}: "
            f"{details.get('error', 'unknown error')}",
            artifact=str(db_path),
            phase="validate_sessions",
        )
    missing_cols = details.get("missing_columns") or []
    missing_tbls = details.get("missing_tables") or []
    missing_idx = details.get("missing_indexes") or []
    if missing_cols or missing_tbls or missing_idx:
        parts = []
        if missing_tbls:
            parts.append("tables=" + ",".join(missing_tbls))
        if missing_cols:
            parts.append("columns=" + ",".join(missing_cols))
        if missing_idx:
            parts.append("indexes=" + ",".join(missing_idx))
        raise MigrationError(
            f"SQLite sessions validation failed for {db_path}: {'; '.join(parts)}",
            artifact=str(db_path),
            phase="validate_sessions",
        )
    return {"ok": True, **details}


def _ensure_index_db_extras(db_path: Path, root: Path) -> None:
    """Apply additive tables/indexes (including ``symbol_edges`` and ``idx_chunk_calls_chunk_id``) and FTS backfill."""
    from . import index_store

    with index_store.IndexStore(root, db_path=db_path) as store:
        with store._lock:
            store._conn.executescript(index_store._SCHEMA_SQL)
            store._ensure_meta()
            store._backfill_fts()
            store._conn.commit()
    _checkpoint_and_detach_wal(db_path)


def _checkpoint_and_detach_wal(db_path: Path) -> None:
    """Checkpoint any WAL frames into the main DB file so it can be replaced safely."""
    conn = sqlite3.connect(str(db_path), timeout=5.0)
    try:
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.commit()
    finally:
        conn.close()
    _sqlite_sidecars_remove(db_path)


def _read_legacy_index_summaries(json_path: Path) -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
    """Best-effort extraction of cached summaries from legacy ``index.json``."""
    try:
        payload = json.loads(json_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}, {}, {}
    if not isinstance(payload, dict):
        return {}, {}, {}
    file_hashes = payload.get("file_hashes") or {}
    file_summaries = payload.get("file_summaries") or {}
    chunk_summaries: dict[str, str] = {}
    for rec in payload.get("chunks") or []:
        if isinstance(rec, dict):
            sha = str(rec.get("sha") or "")
            summ = str(rec.get("summary") or "")
            if sha and summ and sha not in chunk_summaries:
                chunk_summaries[sha] = summ
    return (
        {str(k): str(v) for k, v in file_hashes.items()} if isinstance(file_hashes, dict) else {},
        {str(k): str(v) for k, v in file_summaries.items()} if isinstance(file_summaries, dict) else {},
        chunk_summaries,
    )


def _build_structural_index_to_db(root: Path, cfg, staged_db: Path, *,
                                  legacy_json: Path | None = None) -> dict[str, Any]:
    """Rebuild a structural SQLite index from current disk contents into ``staged_db``."""
    from . import index as index_mod
    from . import index_store, security
    from .select import PY_EXTS, Matcher, select

    r = Path(root).resolve()
    matcher = Matcher.from_files(r)
    exts = index_mod.indexable_exts(cfg)
    files = select([str(r)], r, matcher, exts)

    kept: list[tuple[Path, str]] = []
    for f in files:
        try:
            rel = f.resolve().relative_to(r).as_posix()
        except ValueError:
            continue
        if security.is_sensitive_path(rel):
            continue
        kept.append((f, rel))

    chunks = []
    imports_by_file: dict[str, list[str]] = {}
    hashes_by_rel: dict[str, str] = {}
    stats_by_rel: dict[str, list[int]] = {}
    max_code = index_mod._max_code_bytes(cfg)

    for f, rel in kept:
        raw: bytes | None = None
        st = index_mod.file_stat(f)
        try:
            suffix = f.suffix.lower()
            if (suffix in PY_EXTS or index_mod._ts_available_for(suffix)) and (
                st is None or st[1] <= max_code
            ):
                raw = f.read_bytes()
            got, imps = index_mod._chunk_with_imports(rel, f, cfg, raw=raw)
            chunks.extend(got)
            imports_by_file[rel] = imps
        except (SyntaxError, OSError, UnicodeError):
            pass
        hashes_by_rel[rel] = (
            hashlib.sha256(raw).hexdigest()[:16]
            if raw is not None else index_mod.file_hash(f)
        )
        if st is not None:
            stats_by_rel[rel] = st

    idx = index_mod.Index(
        r,
        chunks,
        file_imports=imports_by_file,
        file_hashes=hashes_by_rel,
        file_stats=stats_by_rel,
    )

    cache = index_mod._load_cache(r)
    legacy_hashes, legacy_file_sums, legacy_chunk_sums = (
        _read_legacy_index_summaries(legacy_json)
        if legacy_json and legacy_json.is_file() else ({}, {}, {})
    )

    for c in chunks:
        if c.sha in cache:
            text = index_mod._entry(cache[c.sha])[0]
            if text and not index_mod._is_prompt_echo_summary(text):
                c.summary = text
        elif c.sha in legacy_chunk_sums:
            c.summary = legacy_chunk_sums[c.sha]

    for rel in idx.files:
        if idx.is_reference(rel) and not getattr(cfg, "summarise_references", False):
            continue
        skel = index_mod._skeleton(idx, rel)
        key = "file:" + hashlib.sha256(skel.encode()).hexdigest()[:16]
        if key in cache:
            text = index_mod._entry(cache[key])[0]
            if text and not index_mod._is_prompt_echo_summary(text):
                idx.file_summaries[rel] = text
                continue
        if (
            rel in legacy_file_sums
            and legacy_file_sums[rel]
            and legacy_hashes.get(rel) == hashes_by_rel.get(rel)
        ):
            idx.file_summaries[rel] = legacy_file_sums[rel]

    records = idx._store_records()
    _ensure_restricted_dir(staged_db.parent)
    with index_store.IndexStore(r, db_path=staged_db) as store:
        for old_rel in store.list_files():
            store.remove_file(old_rel)
        if records:
            store.upsert_files_batch(records)
        store._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_chunk_calls_chunk_id "
            "ON chunk_calls(chunk_id)"
        )
        store._conn.commit()
    _checkpoint_and_detach_wal(staged_db)
    _ensure_restricted_file(staged_db)
    return {"files": len(idx.files), "chunks": len(idx.chunks)}


def _refresh_staged_sqlite_index(root: Path, cfg, staged_db: Path) -> bool:
    """Refresh ``staged_db`` against current disk contents, preserving unchanged summaries & scope."""
    from . import index as index_mod
    from . import index_store, security
    from .select import Matcher, select

    r = Path(root).resolve()
    with index_store.IndexStore(r, db_path=staged_db, read_only=True) as store:
        meta = store.get_all_file_meta()
        chunks = store.get_all_chunks()

    idx = index_mod.Index(
        r,
        chunks,
        {rel: m["summary"] for rel, m in meta.items()},
        {rel: m["hash"] for rel, m in meta.items()},
        {rel: [m["mtime_ns"], m["size"]] for rel, m in meta.items()},
        {rel: list(m["imports"]) for rel, m in meta.items()},
    )
    old_stats = {rel: list(v) for rel, v in idx.file_stats.items()}
    changed, missing = idx.stale()
    stat_refreshed_rels = {
        rel for rel, st in idx.file_stats.items()
        if old_stats.get(rel) != st
    }
    stats_dirty = bool(getattr(idx, "stats_refreshed", False))

    matcher = Matcher.from_files(r)
    exts = index_mod.indexable_exts(cfg)
    on_disk: set[str] = set()
    for f in select([str(r)], r, matcher, exts):
        try:
            rel = f.resolve().relative_to(r).as_posix()
        except ValueError:
            continue
        if not security.is_sensitive_path(rel):
            on_disk.add(rel)

    removed_by_ignore = sorted(set(idx.files) - on_disk - set(missing))
    removed_all = sorted(set(missing) | set(removed_by_ignore))
    added = sorted(on_disk - set(idx.files))

    if not (changed or removed_all or added or stats_dirty):
        return False

    for rel in removed_all:
        idx.forget(rel)
    for rel in changed:
        idx = index_mod.reindex_file(idx, rel, cfg, save=False)
    for rel in added:
        idx = index_mod.reindex_file(idx, rel, cfg, save=False)

    touched = sorted(set(changed) | set(added) | (stat_refreshed_rels & set(idx.files)))
    with index_store.IndexStore(r, db_path=staged_db) as store:
        for rel in removed_all:
            store.remove_file(rel)
        if touched:
            records = [idx._record_for(rel) for rel in touched if rel in set(idx.files)]
            if records:
                store.upsert_files_batch(records)
        store._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_chunk_calls_chunk_id "
            "ON chunk_calls(chunk_id)"
        )
        store._conn.commit()
    _checkpoint_and_detach_wal(staged_db)
    _ensure_restricted_file(staged_db)
    return True


def _check_index_disk_drift_readonly(root: Path, cfg) -> bool:
    """Fast read-only check whether ``.pedacito/index.db`` needs disk refresh."""
    from . import index as index_mod
    from . import security
    from .select import Matcher, select

    r = Path(root).resolve()
    idx = index_mod.Index._load_store(r)
    if idx is None:
        return True
    changed, missing = idx.stale()
    if changed or missing or getattr(idx, "stats_refreshed", False):
        return True
    matcher = Matcher.from_files(r)
    exts = index_mod.indexable_exts(cfg)
    on_disk: set[str] = set()
    for f in select([str(r)], r, matcher, exts):
        try:
            rel = f.resolve().relative_to(r).as_posix()
        except ValueError:
            continue
        if not security.is_sensitive_path(rel):
            on_disk.add(rel)
    if on_disk != set(idx.files):
        return True
    return False


# ---------------------------------------------------------------------------
# Staged migration runner & crash recovery
# ---------------------------------------------------------------------------

def _default_cfg():
    from .config.schema import Config
    return Config()


def _commit_staged_replacement(
    mig_dir: Path,
    journal: dict[str, Any],
    *,
    simulate_failure_stage: str | None = None,
) -> list[str]:
    """Execute replacement, post-replace validation, retirement, and commit."""
    retired: list[str] = []
    artifacts = journal.get("artifacts") or []

    journal["status"] = "replacing"
    _write_journal(mig_dir, journal)

    for item in artifacts:
        target = Path(item["target_path"])
        staged = Path(item["staged_path"]) if item.get("staged_path") else None
        if staged is not None and staged.is_file():
            kind = item.get("kind", "")
            if kind in ("index_db", "sessions_db"):
                _sqlite_sidecars_remove(target)
                _sqlite_sidecars_remove(staged)
            _ensure_restricted_dir(target.parent)
            _ensure_restricted_file(staged)
            os.replace(staged, target)
            _ensure_restricted_file(target)
            item["state"] = "replaced"

    journal["status"] = "replaced"
    _write_journal(mig_dir, journal)

    if simulate_failure_stage == "after_replace":
        raise MigrationError(
            f"simulated interruption after replacement for {artifacts[0]['target_path']}",
            artifact=str(artifacts[0]["target_path"]),
            phase="after_replace",
        )

    # Validate replaced artifacts BEFORE retiring legacy files or committing.
    for item in artifacts:
        target = Path(item["target_path"])
        kind = item.get("kind", "")
        if kind == "index_db":
            validate_sqlite_index(target)
        elif kind == "sessions_db":
            validate_sqlite_sessions(target)

    journal["status"] = "cleaning"
    _write_journal(mig_dir, journal)

    for item in artifacts:
        retire = item.get("retire_path")
        if retire:
            rp = Path(retire)
            rbak = Path(item["retired_backup_path"]) if item.get("retired_backup_path") else None
            if rbak is not None and not rbak.is_file() and rp.is_file():
                _copy_file_restricted(rp, rbak)
            if rp.exists():
                rp.unlink(missing_ok=True)
                retired.append(str(rp))
        item["state"] = "committed"

    mig_id = journal.get("migration_id", "")
    if mig_id:
        staging_dir = mig_dir / STAGING_SUBDIR / mig_id
        shutil.rmtree(staging_dir, ignore_errors=True)

    journal["status"] = "committed"
    _write_journal(mig_dir, journal)
    return retired


def _rollback_or_restore_from_journal(mig_dir: Path, journal: dict[str, Any]) -> None:
    """Restore originals from backup if a replacement was partial/corrupt."""
    for item in journal.get("artifacts") or []:
        target = Path(item["target_path"])
        bak = Path(item["backup_path"]) if item.get("backup_path") else None
        if bak is not None and bak.is_file():
            kind = item.get("kind", "")
            if kind in ("index_db", "sessions_db"):
                _sqlite_sidecars_remove(target)
            _copy_file_restricted(bak, target)
        elif item.get("created_new") and target.exists():
            # Target did not exist before migration; remove half-written target.
            if item.get("kind") in ("index_db", "sessions_db"):
                _sqlite_sidecars_remove(target)
            target.unlink(missing_ok=True)
    mig_id = journal.get("migration_id", "")
    if mig_id:
        shutil.rmtree(mig_dir / STAGING_SUBDIR / mig_id, ignore_errors=True)
    journal["status"] = "rolled_back"
    _write_journal(mig_dir, journal)


def _recover_journal_dir(mig_dir: Path) -> bool:
    """Resume or roll back any unfinished journal in ``mig_dir``. Returns True if resumed."""
    journal = _read_journal(mig_dir)
    if not journal:
        return False
    status = journal.get("status")
    if status in ("committed", "rolled_back"):
        return False
    if status == "corrupt":
        raise MigrationError(
            f"migration journal is corrupt at {mig_dir / JOURNAL_FILE}",
            artifact=str(mig_dir / JOURNAL_FILE),
            phase="recovery",
        )

    artifacts = journal.get("artifacts") or []
    mig_id = str(journal.get("migration_id") or "")

    # Interruption BEFORE replacement: originals are untouched; discard staging and mark rolled_back
    # so the migration re-runs cleanly from current state.
    if status in ("preparing", "backed_up", "staged"):
        for item in artifacts:
            target = Path(item["target_path"])
            bak = Path(item["backup_path"]) if item.get("backup_path") else None
            if not target.exists() and bak is not None and bak.is_file() and not item.get("created_new"):
                _copy_file_restricted(bak, target)
        if mig_id:
            shutil.rmtree(mig_dir / STAGING_SUBDIR / mig_id, ignore_errors=True)
        journal["status"] = "rolled_back"
        _write_journal(mig_dir, journal)
        return True

    # Interruption DURING/AFTER replacement, BEFORE cleanup/commit:
    # Validate replaced targets; if valid, finish cleanup & commit idempotently!
    if status in ("replacing", "replaced", "cleaning"):
        all_valid = True
        for item in artifacts:
            target = Path(item["target_path"])
            kind = item.get("kind", "")
            if not target.is_file():
                staged = Path(item["staged_path"]) if item.get("staged_path") else None
                if staged is not None and staged.is_file():
                    if kind in ("index_db", "sessions_db"):
                        _sqlite_sidecars_remove(target)
                        _sqlite_sidecars_remove(staged)
                    _ensure_restricted_dir(target.parent)
                    os.replace(staged, target)
                    _ensure_restricted_file(target)
                else:
                    all_valid = False
                    break
            try:
                if kind == "index_db":
                    validate_sqlite_index(target)
                elif kind == "sessions_db":
                    validate_sqlite_sessions(target)
            except MigrationError:
                all_valid = False
                break

        if all_valid:
            for item in artifacts:
                retire = item.get("retire_path")
                if retire:
                    rp = Path(retire)
                    rbak = Path(item["retired_backup_path"]) if item.get("retired_backup_path") else None
                    if rbak is not None and not rbak.is_file() and rp.is_file():
                        _copy_file_restricted(rp, rbak)
                    if rp.exists():
                        rp.unlink(missing_ok=True)
                item["state"] = "committed"
            if mig_id:
                shutil.rmtree(mig_dir / STAGING_SUBDIR / mig_id, ignore_errors=True)
            journal["status"] = "committed"
            _write_journal(mig_dir, journal)
            return True

        _rollback_or_restore_from_journal(mig_dir, journal)
        return True

    # Previously failed transaction: ensure originals intact, mark rolled_back so caller can retry/inspect.
    if status == "failed":
        _rollback_or_restore_from_journal(mig_dir, journal)
        return True

    return False


def recover_interrupted_user_migrations(user_dir: Path | None = None) -> bool:
    """Resume/recover any interrupted user-config-dir migration idempotently."""
    if user_dir is None:
        from . import config as config_mod
        user_dir = Path(config_mod.USER_CONFIG).parent
    mig_dir = _migration_dir_for_user(Path(user_dir))
    if not (mig_dir / JOURNAL_FILE).is_file():
        return False
    return _recover_journal_dir(mig_dir)


def recover_interrupted_migrations(root: Path | None, *,
                                   resume: bool = False) -> bool:
    """Resume/recover any interrupted workspace migration under ``root`` idempotently."""
    if root is None:
        return False
    mig_dir = _migration_dir_for_root(Path(root))
    if not (mig_dir / JOURNAL_FILE).is_file():
        return False
    resumed = _recover_journal_dir(mig_dir)
    if resumed and resume:
        detect_and_migrate_workspace(Path(root))
    return resumed


def migrate_legacy_json_index(
    root: Path,
    cfg=None,
    *,
    simulate_failure_stage: str | None = None,
) -> MigrationResult:
    """Rebuild ``.pedacito/index.db`` from current disk contents when legacy ``index.json`` exists.

    Validates the new SQLite DB before retiring ``index.json``, backs up all
    changed/retired files with ``0o700``/``0o600`` permissions (and uses
    ``sqlite3.Connection.backup()`` if a mixed ``index.db`` remnant exists), and
    never resets user-authored state (plans, history, checkpoints, settings).
    """
    r = Path(root).resolve()
    cfg = cfg if cfg is not None else _default_cfg()
    resumed = recover_interrupted_migrations(r)
    before = detect_workspace_artifacts(r)
    idx_status = before.index

    if idx_status.format == "sqlite" and not idx_status.needs_migration:
        return MigrationResult(
            ok=True,
            changed=False,
            resumed_from_journal=resumed,
            detection_before=before,
            detection_after=before,
        )

    if idx_status.format == "missing":
        return MigrationResult(
            ok=True,
            changed=False,
            resumed_from_journal=resumed,
            detection_before=before,
            detection_after=before,
        )

    ped_dir = r / ".pedacito"
    legacy_json = ped_dir / "index.json"
    db_path = ped_dir / "index.db"
    if not legacy_json.exists():
        return migrate_sqlite_index(
            r, cfg, refresh=True, simulate_failure_stage=simulate_failure_stage
        )

    mig_dir = _migration_dir_for_root(r)
    mig_id = f"mig_{uuid.uuid4().hex[:12]}"
    bak_dir = _ensure_restricted_dir(mig_dir / BACKUPS_SUBDIR / mig_id)
    stg_dir = _ensure_restricted_dir(mig_dir / STAGING_SUBDIR / mig_id)

    json_bak = bak_dir / "index.json"
    staged_db = stg_dir / "index.db"
    db_bak: Path | None = None
    backups_made: list[str] = []

    journal: dict[str, Any] = {
        "migration_id": mig_id,
        "status": "preparing",
        "started_at": time.time(),
        "root": str(r),
        "artifacts": [
            {
                "kind": "index_db",
                "target_path": str(db_path),
                "backup_path": None,
                "staged_path": str(staged_db),
                "retire_path": str(legacy_json),
                "retired_backup_path": str(json_bak),
                "created_new": not db_path.exists(),
                "state": "pending",
                "sha256_before": _sha256_file(db_path) if db_path.exists() else "",
            }
        ],
        "error": None,
    }
    _write_journal(mig_dir, journal)

    try:
        # 1. Backup legacy index.json (0o600) and any existing index.db (WAL-consistent)
        _copy_file_restricted(legacy_json, json_bak)
        backups_made.append(str(json_bak))

        mixed_db_valid = False
        if db_path.exists():
            ok_db, _ = _probe_sqlite_index_details(db_path)
            if ok_db:
                mixed_db_valid = True
                db_bak = bak_dir / "index.db"
                _sqlite_wal_backup(db_path, db_bak)
            else:
                db_bak = bak_dir / "index.db.corrupt"
                _copy_file_restricted(db_path, db_bak)
            backups_made.append(str(db_bak))
            journal["artifacts"][0]["backup_path"] = str(db_bak)

        journal["artifacts"][0]["state"] = "backed_up"
        journal["status"] = "backed_up"
        _write_journal(mig_dir, journal)

        if simulate_failure_stage == "after_backup":
            raise MigrationError(
                f"simulated interruption after backup for {legacy_json}",
                artifact=str(legacy_json),
                phase="after_backup",
            )

        # 2. Build or upgrade staged SQLite index
        if mixed_db_valid and db_bak is not None:
            _copy_file_restricted(db_bak, staged_db)
            _ensure_index_db_extras(staged_db, r)
            _refresh_staged_sqlite_index(r, cfg, staged_db)
        else:
            _build_structural_index_to_db(r, cfg, staged_db, legacy_json=legacy_json)

        # 3. Validate staged DB strictly BEFORE touching originals
        validate_sqlite_index(staged_db)
        journal["artifacts"][0]["sha256_staged"] = _sha256_file(staged_db)
        journal["artifacts"][0]["state"] = "staged"
        journal["status"] = "staged"
        _write_journal(mig_dir, journal)

        if simulate_failure_stage == "before_replace":
            raise MigrationError(
                f"simulated interruption before replacement for {db_path}",
                artifact=str(db_path),
                phase="before_replace",
            )

        # 4. Replace, re-validate, retire legacy JSON, and commit
        retired = _commit_staged_replacement(
            mig_dir, journal, simulate_failure_stage=simulate_failure_stage
        )
    except BaseException as exc:
        journal["error"] = str(exc)
        if journal.get("status") not in ("after_replace", "replaced", "cleaning", "committed"):
            # Do NOT wipe staging on simulated interruption so restart recovery tests can exercise it!
            if simulate_failure_stage not in ("after_backup", "before_replace", "after_replace"):
                journal["status"] = "failed"
                _write_journal(mig_dir, journal)
                _rollback_or_restore_from_journal(mig_dir, journal)
        if isinstance(exc, MigrationError):
            raise
        raise MigrationError(
            f"failed migrating legacy index {legacy_json} -> {db_path}: {exc}",
            artifact=str(legacy_json),
            phase="migrate_legacy_json_index",
        ) from exc

    after = detect_workspace_artifacts(r)
    return MigrationResult(
        ok=True,
        changed=True,
        resumed_from_journal=resumed,
        migrated_artifacts=[str(db_path)],
        retired_artifacts=retired,
        backups=backups_made,
        detection_before=before,
        detection_after=after,
    )


def migrate_sqlite_index(
    root: Path,
    cfg=None,
    *,
    refresh: bool = True,
    simulate_failure_stage: str | None = None,
) -> MigrationResult:
    """Upgrade an existing SQLite ``index.db`` (missing indexes/FTS/disk drift)."""
    r = Path(root).resolve()
    cfg = cfg if cfg is not None else _default_cfg()
    resumed = recover_interrupted_migrations(r)
    before = detect_workspace_artifacts(r)
    idx_status = before.index

    if idx_status.format == "missing":
        return MigrationResult(
            ok=True,
            changed=False,
            resumed_from_journal=resumed,
            detection_before=before,
            detection_after=before,
        )

    db_path = r / ".pedacito" / "index.db"
    if idx_status.format == "sqlite_corrupt":
        mig_dir = _migration_dir_for_root(r)
        bak_dir = _ensure_restricted_dir(mig_dir / BACKUPS_SUBDIR / "corrupt_index")
        bak_corrupt = bak_dir / "index.db.corrupt"
        _copy_file_restricted(db_path, bak_corrupt)
        raise MigrationError(
            f"SQLite index is corrupt at {db_path}; original preserved at {bak_corrupt}",
            artifact=str(db_path),
            phase="validate_index",
        )

    if idx_status.format in ("json_only", "json_corrupt", "mixed"):
        return migrate_legacy_json_index(
            r, cfg, simulate_failure_stage=simulate_failure_stage
        )

    needs_schema = bool(idx_status.needs_migration)
    needs_disk = bool(refresh and _check_index_disk_drift_readonly(r, cfg))
    if not needs_schema and not needs_disk:
        return MigrationResult(
            ok=True,
            changed=False,
            resumed_from_journal=resumed,
            detection_before=before,
            detection_after=before,
        )

    mig_dir = _migration_dir_for_root(r)
    mig_id = f"mig_{uuid.uuid4().hex[:12]}"
    bak_dir = _ensure_restricted_dir(mig_dir / BACKUPS_SUBDIR / mig_id)
    stg_dir = _ensure_restricted_dir(mig_dir / STAGING_SUBDIR / mig_id)

    db_bak = bak_dir / "index.db"
    staged_db = stg_dir / "index.db"
    journal: dict[str, Any] = {
        "migration_id": mig_id,
        "status": "preparing",
        "started_at": time.time(),
        "root": str(r),
        "artifacts": [
            {
                "kind": "index_db",
                "target_path": str(db_path),
                "backup_path": str(db_bak),
                "staged_path": str(staged_db),
                "retire_path": None,
                "retired_backup_path": None,
                "created_new": False,
                "state": "pending",
                "sha256_before": _sha256_file(db_path),
            }
        ],
        "error": None,
    }
    _write_journal(mig_dir, journal)

    try:
        _sqlite_wal_backup(db_path, db_bak)
        journal["artifacts"][0]["state"] = "backed_up"
        journal["status"] = "backed_up"
        _write_journal(mig_dir, journal)

        if simulate_failure_stage == "after_backup":
            raise MigrationError(
                f"simulated interruption after backup for {db_path}",
                artifact=str(db_path),
                phase="after_backup",
            )

        _copy_file_restricted(db_bak, staged_db)
        _ensure_index_db_extras(staged_db, r)
        if refresh:
            _refresh_staged_sqlite_index(r, cfg, staged_db)
        validate_sqlite_index(staged_db)

        journal["artifacts"][0]["sha256_staged"] = _sha256_file(staged_db)
        journal["artifacts"][0]["state"] = "staged"
        journal["status"] = "staged"
        _write_journal(mig_dir, journal)

        if simulate_failure_stage == "before_replace":
            raise MigrationError(
                f"simulated interruption before replacement for {db_path}",
                artifact=str(db_path),
                phase="before_replace",
            )

        _commit_staged_replacement(
            mig_dir, journal, simulate_failure_stage=simulate_failure_stage
        )
    except BaseException as exc:
        journal["error"] = str(exc)
        if simulate_failure_stage not in ("after_backup", "before_replace", "after_replace"):
            journal["status"] = "failed"
            _write_journal(mig_dir, journal)
            _rollback_or_restore_from_journal(mig_dir, journal)
        if isinstance(exc, MigrationError):
            raise
        raise MigrationError(
            f"failed migrating SQLite index {db_path}: {exc}",
            artifact=str(db_path),
            phase="migrate_sqlite_index",
        ) from exc

    after = detect_workspace_artifacts(r)
    return MigrationResult(
        ok=True,
        changed=True,
        resumed_from_journal=resumed,
        migrated_artifacts=[str(db_path)],
        backups=[str(db_bak)],
        detection_before=before,
        detection_after=after,
    )


def migrate_sessions_db(root: Path | None) -> dict[str, Any]:
    """WAL-back up and upgrade ``sessions.db`` when schema/indexes/FTS lag."""
    from . import config as config_mod
    from . import session_store

    if root is None:
        db_path = Path(config_mod.USER_STATE_DIR) / session_store.GLOBAL_SESSIONS_SUBDIR / session_store.DB_NAME
        mig_dir = _migration_dir_for_user(Path(config_mod.USER_STATE_DIR))
        status = detect_sessions_format(None, user_state_dir=config_mod.USER_STATE_DIR)
    else:
        r = Path(root).resolve()
        db_path = r / ".pedacito" / session_store.DB_NAME
        mig_dir = _migration_dir_for_root(r)
        status = detect_sessions_format(r)

    if status.format in ("missing", "markdown_only", "sqlite", "mixed"):
        if not status.needs_migration:
            return {"changed": False, "backup": None}

    if status.format == "sqlite_corrupt":
        bak_dir = _ensure_restricted_dir(mig_dir / BACKUPS_SUBDIR / "corrupt_sessions")
        bak = bak_dir / session_store.DB_NAME
        _copy_file_restricted(db_path, bak)
        raise MigrationError(
            f"sessions database is corrupt at {db_path}; original preserved at {bak}",
            artifact=str(db_path),
            phase="validate_sessions",
        )

    mig_id = f"mig_{uuid.uuid4().hex[:12]}"
    bak_dir = _ensure_restricted_dir(mig_dir / BACKUPS_SUBDIR / mig_id)
    stg_dir = _ensure_restricted_dir(mig_dir / STAGING_SUBDIR / mig_id)
    db_bak = bak_dir / session_store.DB_NAME
    staged_db = stg_dir / session_store.DB_NAME

    journal: dict[str, Any] = {
        "migration_id": mig_id,
        "status": "preparing",
        "started_at": time.time(),
        "root": str(root) if root is not None else None,
        "artifacts": [
            {
                "kind": "sessions_db",
                "target_path": str(db_path),
                "backup_path": str(db_bak),
                "staged_path": str(staged_db),
                "retire_path": None,
                "retired_backup_path": None,
                "created_new": False,
                "state": "pending",
                "sha256_before": _sha256_file(db_path),
            }
        ],
        "error": None,
    }
    _write_journal(mig_dir, journal)
    try:
        _sqlite_wal_backup(db_path, db_bak)
        journal["artifacts"][0]["state"] = "backed_up"
        journal["status"] = "backed_up"
        _write_journal(mig_dir, journal)

        _copy_file_restricted(db_bak, staged_db)
        # Run SessionStore's built-in idempotent migration on a temporary copy via SQLiteStore
        from .sqlite_store import SQLiteStore
        with SQLiteStore(staged_db) as raw_store:
            with raw_store._lock:
                raw_store._conn.executescript(session_store._SCHEMA_SQL)
                # Ensure legacy v1 columns on sessions table
                cols = {
                    row[1]
                    for row in raw_store._conn.execute(
                        "PRAGMA table_info(sessions)"
                    ).fetchall()
                }
                for name, decl in (
                    ("pinned", "INTEGER NOT NULL DEFAULT 0"),
                    ("archived", "INTEGER NOT NULL DEFAULT 0"),
                    ("git_branch", "TEXT NOT NULL DEFAULT ''"),
                    ("pr_url", "TEXT NOT NULL DEFAULT ''"),
                ):
                    if name not in cols:
                        raw_store._conn.execute(
                            f"ALTER TABLE sessions ADD COLUMN {name} {decl}"
                        )
                raw_store._conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_sessions_pinned_updated "
                    "ON sessions(pinned DESC, updated_at DESC)"
                )
                raw_store._conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_sessions_branch "
                    "ON sessions(git_branch)"
                )
                raw_store._conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_sessions_archived "
                    "ON sessions(archived)"
                )
                try:
                    raw_store._conn.execute(
                        "CREATE VIRTUAL TABLE IF NOT EXISTS turns_fts USING fts5("
                        "session_id UNINDEXED, turn_id UNINDEXED, role UNINDEXED, "
                        "content, tokenize='unicode61')"
                    )
                    total_t = int(
                        raw_store._conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0]
                    )
                    fts_t = int(
                        raw_store._conn.execute("SELECT COUNT(*) FROM turns_fts").fetchone()[0]
                    )
                    if total_t > 0 and fts_t < total_t:
                        raw_store._conn.execute("DELETE FROM turns_fts")
                        raw_store._conn.execute(
                            "INSERT INTO turns_fts(rowid, session_id, turn_id, role, content) "
                            "SELECT rowid, session_id, turn_id, role, content FROM turns"
                        )
                except sqlite3.OperationalError:
                    pass
                raw_store._conn.execute(
                    "INSERT OR REPLACE INTO schema_meta(key, value) VALUES (?, ?)",
                    ("schema_version", str(session_store.SCHEMA_VERSION)),
                )
                raw_store._conn.execute(
                    f"PRAGMA user_version = {session_store.USER_VERSION}"
                )
                raw_store._conn.commit()
        _checkpoint_and_detach_wal(staged_db)
        validate_sqlite_sessions(staged_db)

        journal["artifacts"][0]["sha256_staged"] = _sha256_file(staged_db)
        journal["artifacts"][0]["state"] = "staged"
        journal["status"] = "staged"
        _write_journal(mig_dir, journal)

        _commit_staged_replacement(mig_dir, journal)
    except BaseException as exc:
        journal["error"] = str(exc)
        journal["status"] = "failed"
        _write_journal(mig_dir, journal)
        _rollback_or_restore_from_journal(mig_dir, journal)
        if isinstance(exc, MigrationError):
            raise
        raise MigrationError(
            f"failed migrating sessions database {db_path}: {exc}",
            artifact=str(db_path),
            phase="migrate_sessions_db",
        ) from exc

    return {"changed": True, "backup": str(db_bak)}


def detect_and_migrate_workspace(
    root: Path | None = None,
    cfg=None,
    *,
    user_config: Path | None = None,
    cards_path: Path | None = None,
    refresh_index: bool = True,
    dry_run: bool = False,
) -> MigrationResult:
    """Detect all artifacts independently and migrate any outdated workspace/state.

    Idempotent: a second reopen on an already-migrated workspace is a clean no-op.
    Never discards unknown user data, never relaxes permission booleans, and
    never resets plans, history, checkpoints, backups, or settings.
    """
    from . import config as config_mod

    u_cfg = Path(user_config) if user_config is not None else Path(config_mod.USER_CONFIG)
    c_path = Path(cards_path) if cards_path is not None else (u_cfg.parent / "model_cards.json")

    resumed_user = recover_interrupted_user_migrations(u_cfg.parent)
    resumed_proj = recover_interrupted_migrations(root)
    resumed = bool(resumed_user or resumed_proj)

    plan_file = str(getattr(cfg, "auto_plan_file", "PLAN.md") or "PLAN.md")
    before = detect_workspace_artifacts(
        root,
        user_config=u_cfg,
        cards_path=c_path,
        plan_file=plan_file,
        quick_check=bool(refresh_index),
    )

    if dry_run:
        cards_dry = migrate_calibration_cards(c_path, dry_run=True)
        return MigrationResult(
            ok=True,
            changed=False,
            resumed_from_journal=resumed,
            recalibration_needed=cards_dry["recalibration_needed"],
            detection_before=before,
            detection_after=before,
        )

    migrated: list[str] = []
    retired: list[str] = []
    backups: list[str] = []
    warnings: list[str] = []

    # 1. Calibration cards: flag incompatible cards instead of deleting/crashing
    if before.calibration_cards.needs_migration or before.calibration_cards.format in (
        "corrupt",
        "needs_recalibration",
    ):
        cards_res = migrate_calibration_cards(c_path, dry_run=False)
        if cards_res["changed"]:
            migrated.append(str(c_path))
            if cards_res["backup"]:
                backups.append(cards_res["backup"])
        recalibration_needed = cards_res["recalibration_needed"]
    else:
        recalibration_needed = []

    # 2. User / project config validation check (pre-parse migration happens on load)
    for label_key, cfg_status in (("user_config", before.user_config),
                                  ("project_config", before.project_config)):
        if cfg_status.format in ("utf16_invalid", "toml_invalid"):
            raise MigrationError(
                f"{label_key} is invalid at {cfg_status.path}: "
                f"{cfg_status.details.get('error', cfg_status.format)}",
                artifact=cfg_status.path,
                phase=label_key,
            )
        if cfg_status.path and cfg_status.format == "legacy_toml":
            try:
                raw_text = Path(cfg_status.path).read_bytes()
                if raw_text.startswith(b"\xef\xbb\xbf"):
                    raw_text = raw_text[3:]
                raw_dict = tomllib.loads(raw_text.decode("utf-8"))
                migrate_settings_dict(raw_dict, apply_defaults=False, preserve_unknown=True)
            except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
                raise MigrationError(
                    f"{label_key} failed settings check at {cfg_status.path}: {exc}",
                    artifact=cfg_status.path,
                    phase=label_key,
                ) from exc
        if cfg_status.path:
            cfg_file = Path(cfg_status.path)
            for backup in [cfg_file.with_name(cfg_file.name + ".bak"),
                           *cfg_file.parent.glob(cfg_file.name + ".reset.*.bak")]:
                if backup.is_file():
                    _ensure_restricted_file(backup)

    # 3. Project index & sessions DB (when root is given)
    if root is not None:
        r = Path(root).resolve()
        if before.index.format in ("json_only", "json_corrupt", "mixed"):
            idx_res = migrate_legacy_json_index(r, cfg)
            migrated.extend(idx_res.migrated_artifacts)
            retired.extend(idx_res.retired_artifacts)
            backups.extend(idx_res.backups)
        elif before.index.format in ("sqlite_needs_upgrade", "sqlite_corrupt") or (
            before.index.format == "sqlite" and refresh_index
        ):
            idx_res = migrate_sqlite_index(r, cfg, refresh=refresh_index)
            migrated.extend(idx_res.migrated_artifacts)
            retired.extend(idx_res.retired_artifacts)
            backups.extend(idx_res.backups)

        if before.sessions.needs_migration or before.sessions.format in (
            "sqlite_needs_upgrade",
            "sqlite_corrupt",
        ):
            sess_res = migrate_sessions_db(r)
            if sess_res["changed"]:
                migrated.append(str(r / ".pedacito" / "sessions.db"))
                if sess_res["backup"]:
                    backups.append(sess_res["backup"])
    else:
        if before.sessions.needs_migration or before.sessions.format in (
            "sqlite_needs_upgrade",
            "sqlite_corrupt",
        ):
            sess_res = migrate_sessions_db(None)
            if sess_res["changed"]:
                migrated.append(str(before.sessions.path or "sessions.db"))
                if sess_res["backup"]:
                    backups.append(sess_res["backup"])

    changed = bool(migrated or retired)
    after = (
        detect_workspace_artifacts(
            root, user_config=u_cfg, cards_path=c_path, plan_file=plan_file
        )
        if changed
        else before
    )
    return MigrationResult(
        ok=True,
        changed=changed,
        resumed_from_journal=resumed,
        migrated_artifacts=migrated,
        retired_artifacts=retired,
        recalibration_needed=recalibration_needed,
        backups=backups,
        warnings=warnings,
        detection_before=before,
        detection_after=after,
    )
