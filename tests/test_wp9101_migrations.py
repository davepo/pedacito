"""WP-9101 Task 1B: Direct all-tag upgrade, settings migration, and crash recovery.

Covers:
1. Artifact-independent format detection (never inferred from package version).
2. JSON-era (v0.2.0-v0.5.4) structural SQLite rebuild + safe retirement only after validation.
3. SQLite-era (v0.6.0-v0.9.0 + v0.8.1 8715e5a) missing-index upgrade, disk refresh
   (adds/deletes/renames/edits/ignore changes), unchanged-summary/scope preservation,
   and mixed JSON/SQLite remnants.
4. Newer global config opening an older untouched project and a second project of a
   different vintage, preserving credential references and EXEC_FIELDS trust gates.
5. Pre-parse legacy/renamed settings migration without discarding unknown user data
   or relaxing permission booleans (allow_subagents, auto_route_allow_hosted,
   auto_resume_rate_limits, allow_shell, allow_write, sandbox).
6. Incompatible calibration cards flagged for recalibration (never deleted/crashing).
7. Restricted backup permissions (0o700/0o600), WAL-consistent SQLite backups,
   simulated interruption BEFORE and AFTER replacement with idempotent recovery,
   second-reopen idempotence, and clear errors naming the exact affected artifact.
"""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import config as config_mod
from pedacito import index as index_mod
from pedacito import index_store, migrations, modelcard, session_store
from pedacito.config import Config
from pedacito.llm.thinking_wire import resolve_requested_thinking_level


def _write_file(root: Path, rel: str, text: str) -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


def _make_legacy_json_workspace(root: Path) -> Path:
    """Create a v0.2.0-v0.5.4 style workspace with index.json + user-authored state."""
    _write_file(
        root,
        "src/calc.py",
        "def add_numbers(a, b):\n    return a + b\n\n"
        "def multiply_numbers(a, b):\n    return a * b\n",
    )
    _write_file(root, "README.md", "# Legacy Project\n")
    _write_file(root, "PLAN.md", "- [ ] Keep my authored plan\n")
    _write_file(root, ".pedacito/plans/feature.md", "# Saved plan\n")
    _write_file(root, ".pedacito/plans/archive/old.md", "# Archived plan\n")
    _write_file(root, ".pedacito/sessions/20250101-120000.md", "# Old session\n")
    _write_file(root, ".pedacito/backups/20250101-120000/src/calc.py", "# backup\n")
    _write_file(
        root,
        ".pedacito/checkpoints/index.json",
        json.dumps({"version": 1, "head": "cp_1", "entries": [{"id": "cp_1"}]}),
    )
    _write_file(
        root,
        ".pedacito/checkpoints/20250101-120000-ask.json",
        json.dumps({"version": 1, "cmd": "ask", "task": "old task", "messages": [], "reply": "ok"}),
    )

    legacy_payload = {
        "version": 1,
        "root": str(root),
        "file_summaries": {"src/calc.py": "Legacy file summary for calc."},
        "file_hashes": {"src/calc.py": index_mod.file_hash(root / "src/calc.py")},
        "file_stats": {},
        "file_imports": {"src/calc.py": []},
        "chunks": [],
    }
    _write_file(root, ".pedacito/index.json", json.dumps(legacy_payload))
    return root


def _make_v081_sqlite_workspace(root: Path) -> tuple[Path, Path]:
    """Create a v0.8.1 (8715e5a) SQLite index.db missing idx_chunk_calls_chunk_id."""
    _write_file(root, "unchanged.py", "def stable_helper():\n    return 42\n")
    _write_file(root, "edited.py", "def edit_me():\n    return 1\n")
    _write_file(root, "deleted.py", "def gone_soon():\n    return 0\n")
    _write_file(root, "ignored_later.py", "def ignore_me():\n    return -1\n")

    cfg = Config()
    idx = index_mod.build([str(root)], cfg, client=None, root=root, summarise=False, verbose=False)
    # Give unchanged.py a persisted summary so we can verify summary preservation.
    idx.file_summaries["unchanged.py"] = "Preserved summary for stable_helper."
    for c in idx.in_file("unchanged.py"):
        c.summary = "Returns constant 42."
    idx.save()

    db_path = root / ".pedacito" / "index.db"
    # Simulate v0.8.1 schema: schema_version=1, user_version=2, WITHOUT idx_chunk_calls_chunk_id.
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("DROP INDEX IF EXISTS idx_chunk_calls_chunk_id")
        conn.commit()
    finally:
        conn.close()
    return root, db_path


# ---------------------------------------------------------------------------
# 1. JSON-era workspace -> structural SQLite rebuild + safe retirement
# ---------------------------------------------------------------------------

def test_json_era_workspace_rebuild_and_preserves_user_state(tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_CONFIG", tmp_path / "home" / "config.toml")
    root = _make_legacy_json_workspace(tmp_path / "proj_json")

    det = migrations.detect_workspace_artifacts(root, user_config=tmp_path / "home" / "config.toml")
    assert det.index.format == "json_only"
    assert det.index.needs_migration is True
    assert det.sessions.format == "markdown_only"
    assert det.checkpoints.format == "mixed"
    assert det.plans.format == "active_and_archived"
    assert det.backups.format == "present"

    res = migrations.migrate_legacy_json_index(root)
    assert res.ok is True
    assert res.changed is True
    assert (root / ".pedacito" / "index.db").is_file()
    assert not (root / ".pedacito" / "index.json").exists()
    assert res.retired_artifacts == [str(root / ".pedacito" / "index.json")]

    # Backup of retired index.json exists with restricted permissions
    assert res.backups
    bak_json = Path(res.backups[0])
    assert bak_json.is_file()
    if os.name == "posix":
        assert stat.S_IMODE(bak_json.stat().st_mode) == 0o600
        assert stat.S_IMODE(bak_json.parent.stat().st_mode) == 0o700

    # User-authored state strictly preserved
    assert (root / "PLAN.md").read_text(encoding="utf-8") == "- [ ] Keep my authored plan\n"
    assert (root / ".pedacito/plans/feature.md").is_file()
    assert (root / ".pedacito/plans/archive/old.md").is_file()
    assert (root / ".pedacito/sessions/20250101-120000.md").is_file()
    assert (root / ".pedacito/backups/20250101-120000/src/calc.py").is_file()
    assert (root / ".pedacito/checkpoints/index.json").is_file()
    assert (root / ".pedacito/checkpoints/20250101-120000-ask.json").is_file()

    # Reopen via Index.load + symbol & FTS5 search
    reopened = index_mod.Index.load(root)
    assert reopened is not None
    assert "src/calc.py" in reopened.files
    assert reopened.file_summaries.get("src/calc.py") == "Legacy file summary for calc."
    assert reopened.find_symbol("add_numbers")
    with index_store.IndexStore(root, read_only=True) as store:
        hits = store.search_fts("multiply_numbers")
        assert hits and any(c.qualname == "multiply_numbers" for _, c in hits)


def test_legacy_json_not_retired_when_validation_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_CONFIG", tmp_path / "home" / "config.toml")
    root = _make_legacy_json_workspace(tmp_path / "proj_fail_val")

    def boom_validate(db_path, *, check_fts=True):
        raise migrations.MigrationError(
            f"forced validation failure for {db_path}",
            artifact=str(db_path),
            phase="validate_index",
        )

    monkeypatch.setattr(migrations, "validate_sqlite_index", boom_validate)

    with pytest.raises(migrations.MigrationError) as exc_info:
        migrations.migrate_legacy_json_index(root)
    assert "index.db" in str(exc_info.value)
    assert exc_info.value.artifact is not None
    # Legacy JSON MUST still be intact because validation failed!
    assert (root / ".pedacito" / "index.json").is_file()
    assert not (root / ".pedacito" / "index.db").exists()


# ---------------------------------------------------------------------------
# 2. SQLite-era (v0.8.1 8715e5a) upgrade, disk refresh & mixed remnants
# ---------------------------------------------------------------------------

def test_v081_sqlite_upgrade_missing_index_and_disk_refresh(tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_CONFIG", tmp_path / "home" / "config.toml")
    root, db_path = _make_v081_sqlite_workspace(tmp_path / "proj_v081")

    # Detection sees missing idx_chunk_calls_chunk_id even though schema_version == 1
    det = migrations.detect_index_format(root)
    assert det.format == "sqlite_needs_upgrade"
    assert det.needs_migration is True
    assert "idx_chunk_calls_chunk_id" in det.details["db"]["missing_indexes"]

    # Mutate disk externally before opening in v0.9.1:
    # edit, delete, rename, add, and change .pedacitoignore rules
    _write_file(root, "edited.py", "def edit_me_v2():\n    return 99\n")
    (root / "deleted.py").unlink()
    _write_file(root, "added.py", "def brand_new():\n    return 'hi'\n")
    _write_file(root, ".pedacitoignore", ".pedacito/\nignored_later.py\n")

    res = migrations.detect_and_migrate_workspace(root)
    assert res.ok is True
    assert res.changed is True
    assert res.detection_after is not None
    assert res.detection_after.index.format == "sqlite"
    assert res.detection_after.index.needs_migration is False
    assert res.detection_after.index.details["db"]["missing_indexes"] == []

    # Verify index.db contents, search, symbols, preserved summary & scope
    reopened = index_mod.Index.load(root)
    assert reopened is not None
    assert "unchanged.py" in reopened.files
    assert "edited.py" in reopened.files
    assert "added.py" in reopened.files
    assert "deleted.py" not in reopened.files
    assert "ignored_later.py" not in reopened.files
    assert reopened.file_summaries.get("unchanged.py") == "Preserved summary for stable_helper."
    assert reopened.find_symbol("edit_me_v2")
    assert reopened.find_symbol("brand_new")
    assert (root / ".pedacitoignore").read_text(encoding="utf-8") == ".pedacito/\nignored_later.py\n"

    with index_store.IndexStore(root, read_only=True) as store:
        assert store.search_fts("brand_new")
        assert store.search_fts("stable_helper")

    # Second reopen is a clean no-op
    res2 = migrations.detect_and_migrate_workspace(root)
    assert res2.ok is True
    assert res2.changed is False
    assert res2.backups == []


def test_mixed_json_and_sqlite_remnants_and_legacy_sessions_db(tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_CONFIG", tmp_path / "home" / "config.toml")
    root, db_path = _make_v081_sqlite_workspace(tmp_path / "proj_mixed")
    # Leave a stale index.json remnant alongside index.db
    _write_file(root, ".pedacito/index.json", json.dumps({"version": 1, "chunks": []}))

    # Also create a v1 sessions.db missing v2/v3 columns & compaction_archives & turns_fts
    sess_db = root / ".pedacito" / "sessions.db"
    conn = sqlite3.connect(str(sess_db))
    try:
        conn.executescript(
            """
            CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            INSERT INTO schema_meta(key, value) VALUES ('schema_version', '1');
            CREATE TABLE sessions (
                session_id TEXT PRIMARY KEY,
                project_root TEXT NOT NULL,
                title TEXT NOT NULL DEFAULT '',
                mode TEXT NOT NULL DEFAULT 'ask',
                active_branch TEXT NOT NULL DEFAULT 'main',
                head_turn_id TEXT,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                metadata_json TEXT NOT NULL DEFAULT '{}'
            );
            CREATE TABLE branches (
                session_id TEXT NOT NULL,
                branch_name TEXT NOT NULL,
                head_turn_id TEXT,
                created_at REAL NOT NULL,
                PRIMARY KEY (session_id, branch_name)
            );
            CREATE TABLE turns (
                turn_id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                branch_name TEXT NOT NULL DEFAULT 'main',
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
                metadata_json TEXT NOT NULL DEFAULT '{}'
            );
            """
        )
        conn.execute(
            "INSERT INTO sessions VALUES ('ses_old', ?, 'Legacy Chat', 'chat', 'main', 'trn_1', 1.0, 2.0, '{}')",
            (str(root),),
        )
        conn.execute("INSERT INTO branches VALUES ('ses_old', 'main', 'trn_1', 1.0)")
        conn.execute(
            "INSERT INTO turns VALUES ('trn_1', 'ses_old', 'main', NULL, 1, 'user', 'hello legacy history', '', '', '', 0, 0, 0.0, 1.5, '{}')"
        )
        conn.commit()
    finally:
        conn.close()

    det = migrations.detect_workspace_artifacts(root, user_config=tmp_path / "home" / "config.toml")
    assert det.index.format == "mixed"
    assert det.sessions.format == "sqlite_needs_upgrade"

    res = migrations.detect_and_migrate_workspace(root)
    assert res.ok is True
    assert res.changed is True
    assert not (root / ".pedacito" / "index.json").exists()
    assert det.index.path in res.migrated_artifacts or str(db_path) in res.migrated_artifacts
    assert str(sess_db) in res.migrated_artifacts

    # Old session and turn data preserved & searchable after upgrade
    with session_store.SessionStore(root) as sstore:
        rec = sstore.get_session("ses_old")
        assert rec is not None
        assert rec.title == "Legacy Chat"
        turns = sstore.list_turns("ses_old")
        assert len(turns) == 1 and turns[0].content == "hello legacy history"
        hits = sstore.search("legacy history")
        assert hits and hits[0].session_id == "ses_old"


def test_mixed_remnants_with_corrupt_index_db_rebuilds_from_disk(tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_CONFIG", tmp_path / "home" / "config.toml")
    root = _make_legacy_json_workspace(tmp_path / "proj_mixed_corrupt")
    _write_file(root, ".pedacito/index.db", "corrupt sqlite bytes")

    det = migrations.detect_index_format(root)
    assert det.format == "mixed"
    assert det.details["db_valid"] is False

    res = migrations.detect_and_migrate_workspace(root)
    assert res.ok is True
    assert res.changed is True
    assert not (root / ".pedacito" / "index.json").exists()
    reopened = index_mod.Index.load(root)
    assert reopened is not None and "src/calc.py" in reopened.files


# ---------------------------------------------------------------------------
# 3. Newer global config opening two projects of different vintages
# ---------------------------------------------------------------------------

def test_newer_global_config_opens_two_different_vintage_projects(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    user_cfg = home / "config.toml"
    user_cfg.write_text(
        """
persona_pack = "the_fixer"
allow_subagents = false
auto_route_allow_hosted = false
auto_resume_rate_limits = false

[universal]
vram_gb = 16
base_url = "http://127.0.0.1:1234/v1"
model = "qwen3-14b"

[credentials."deepseek:payg"]
provider = "deepseek"
api_key_env = "DEEPSEEK_PAYG_KEY"
billing_mode = "payg"
custom_label = "Personal PAYG"
""".strip()
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(config_mod, "USER_CONFIG", user_cfg)

    # Project A: older untouched v0.4.x JSON-era project with legacy .pedacito.toml
    proj_a = _make_legacy_json_workspace(tmp_path / "proj_a_v04")
    _write_file(
        proj_a,
        ".pedacito.toml",
        """
[lmstudio]
endpoint = "http://127.0.0.1:11434/v1"
model_name = "qwen2.5-7b"
n_ctx = 16384
disable_thinking = true
picard_mode = true
allow_shell = true
""".strip()
        + "\n",
    )

    # Project B: v0.8.1 SQLite-era project with retired key + credential_ref
    proj_b, _ = _make_v081_sqlite_workspace(tmp_path / "proj_b_v081")
    _write_file(
        proj_b,
        ".pedacito.toml",
        """
draft_model = "old-draft"
[profiles.hosted_work]
provider = "deepseek"
model = "deepseek-chat"
credential_ref = "deepseek:payg"
""".strip()
        + "\n",
    )
    config_mod.trust_project(proj_b / ".pedacito.toml")

    # Untrusted Project A: EXEC_FIELDS (including migrated `base_url` & `allow_shell`) must be dropped!
    cfg_a_untrusted = config_mod.load(
        root=proj_a, use_env=False, require_hardware=False,
        warn_budgets=False, upgrade_user_config=False,
    )
    assert cfg_a_untrusted.allow_shell is False
    assert cfg_a_untrusted.base_url == "http://127.0.0.1:1234/v1"  # user config kept
    assert cfg_a_untrusted.context_tokens == 16384  # non-exec n_ctx applied
    assert resolve_requested_thinking_level(cfg_a_untrusted) == "off"
    assert cfg_a_untrusted.persona_pack == "the_fixer"  # explicit user config wins
    assert cfg_a_untrusted.allow_subagents is False
    assert cfg_a_untrusted.auto_route_allow_hosted is False
    assert cfg_a_untrusted.auto_resume_rate_limits is False

    # Trusted Project A: migrated endpoint/model_name apply cleanly
    config_mod.trust_project(proj_a / ".pedacito.toml")
    cfg_a_trusted = config_mod.load(
        root=proj_a, use_env=False, require_hardware=False,
        warn_budgets=False, upgrade_user_config=False,
    )
    assert cfg_a_trusted.base_url == "http://127.0.0.1:11434/v1"
    assert cfg_a_trusted.model == "qwen2.5-7b"
    assert cfg_a_trusted.allow_subagents is False

    # Project B opens with its own vintage config & credential_ref -> api_key_ref resolution
    cfg_b = config_mod.load(
        root=proj_b, profile="hosted_work", use_env=False,
        require_hardware=False, warn_budgets=False, upgrade_user_config=False,
    )
    assert cfg_b.api_key_ref == "deepseek:payg"
    assert cfg_b.api_key_env == "DEEPSEEK_PAYG_KEY"
    assert cfg_b.billing_mode == "payg"
    assert cfg_b.credentials["deepseek:payg"]["custom_label"] == "Personal PAYG"
    assert cfg_b.allow_subagents is False
    assert cfg_b.auto_route_allow_hosted is False
    assert cfg_b.auto_resume_rate_limits is False


# ---------------------------------------------------------------------------
# 4. Pre-parse settings migration, unknown data preservation & permissions
# ---------------------------------------------------------------------------

def test_settings_migration_renames_preserves_unknown_and_never_relaxes_permissions(tmp_path):
    raw = {
        "universal": {
            "disable_thinking": True,
            "picard_mode": True,
            "allow_auto_route_hosted": False,
            "auto_resume": False,
            "vram": 24,
            "user_custom_note": "keep this metadata",
        },
        "agent": {
            "allow_subagents": False,
            "allow_shell": False,
            "allow_write": False,
            "sandbox": True,
        },
        "profiles": {
            "legacy": {
                "endpoint": "http://127.0.0.1:8080/v1",
                "model_name": "gemma-3-12b",
                "api_key_var": "MY_KEY_ENV",
                "keyring_ref": "pedacito/myacct",
                "credential_ref": "slot:1",
                "n_ctx": 32768,
            },
            "explicit_wins": {
                "endpoint": "http://old.invalid/v1",
                "base_url": "http://127.0.0.1:9999/v1",
                "model_id": "old-model",
                "model": "new-model",
            },
        },
        "custom_extension_section": {"foo": "bar", "count": 3},
    }

    migrated = migrations.migrate_settings_dict(raw, apply_defaults=True, preserve_unknown=True)
    assert migrated["universal"]["thinking_level"] == "off"
    assert migrated["universal"]["disable_thinking"] is True
    assert migrated["universal"]["persona_pack"] == "the_captain"
    assert migrated["universal"]["picard_mode"] is True
    assert migrated["universal"]["auto_route_allow_hosted"] is False
    assert migrated["universal"]["auto_resume_rate_limits"] is False
    assert migrated["universal"]["vram_gb"] == 24
    # Unknown user data preserved!
    assert migrated["universal"]["user_custom_note"] == "keep this metadata"
    assert migrated["custom_extension_section"] == {"foo": "bar", "count": 3}

    # Legacy profile/endpoint keys migrated & explicit overrides win
    prof_leg = migrated["profiles"]["legacy"]
    assert prof_leg["base_url"] == "http://127.0.0.1:8080/v1"
    assert prof_leg["model"] == "gemma-3-12b"
    assert prof_leg["api_key_env"] == "MY_KEY_ENV"
    assert prof_leg["api_key_keyring"] == "pedacito/myacct"
    assert prof_leg["api_key_ref"] == "slot:1"
    assert prof_leg["context_tokens"] == 32768

    prof_win = migrated["profiles"]["explicit_wins"]
    assert prof_win["base_url"] == "http://127.0.0.1:9999/v1"
    assert prof_win["model"] == "new-model"

    # Permission booleans never relaxed
    assert migrated["agent"]["allow_subagents"] is False
    assert migrated["agent"]["allow_shell"] is False
    assert migrated["agent"]["allow_write"] is False
    assert migrated["agent"]["sandbox"] is True
    assert migrated.get("allow_subagents", False) is False
    assert migrated.get("auto_route_allow_hosted", False) is False
    assert migrated.get("auto_resume_rate_limits", False) is False

    # Enforce refusal guard directly
    with pytest.raises(migrations.MigrationError, match="relax permission"):
        migrations._enforce_no_permission_relaxation(
            {"allow_subagents": False},
            {"allow_subagents": True},
        )
    with pytest.raises(migrations.MigrationError, match="weaken guard"):
        migrations._enforce_no_permission_relaxation(
            {"sandbox": True},
            {"sandbox": False},
        )


# ---------------------------------------------------------------------------
# 5. Incompatible calibration cards flagged (not deleted)
# ---------------------------------------------------------------------------

def test_incompatible_calibration_cards_flagged_not_deleted(tmp_path):
    cards_path = tmp_path / "model_cards.json"
    cards = {
        "http://127.0.0.1:1234/v1|v1-model": {
            "version": 1,
            "key": "http://127.0.0.1:1234/v1|v1-model",
            "model": "v1-model",
            "url": "http://127.0.0.1:1234/v1",
            "ts": time.time(),
            "measured": {"overall": 0.7},
            "choices": {"prompt_pack": "small"},
            "user_note": "keep my v1 note",
        },
        "http://127.0.0.1:1234/v1|future-model": {
            "version": 99,
            "key": "http://127.0.0.1:1234/v1|future-model",
            "model": "future-model",
            "url": "http://127.0.0.1:1234/v1",
            "ts": time.time(),
            "measured": {},
            "choices": {},
        },
        "http://127.0.0.1:1234/v1|valid-v2": {
            "version": modelcard.CARD_VERSION,
            "key": "http://127.0.0.1:1234/v1|valid-v2",
            "model": "valid-v2",
            "url": "http://127.0.0.1:1234/v1",
            "ts": time.time(),
            "measured": {"overall": 0.9},
            "choices": {"temperature": 0.2, "temperature_answer": 0.3},
        },
    }
    cards_path.write_text(json.dumps(cards), encoding="utf-8")

    det = migrations.detect_calibration_cards_format(cards_path)
    assert det.format == "needs_recalibration"
    assert det.needs_migration is True
    assert len(det.details["incompatible_cards"]) == 2

    res = migrations.migrate_calibration_cards(cards_path)
    assert res["changed"] is True
    assert res["preserved"] == 3
    assert len(res["recalibration_needed"]) == 2
    assert res["backup"] is not None
    if os.name == "posix":
        assert stat.S_IMODE(Path(res["backup"]).stat().st_mode) == 0o600

    reloaded = json.loads(cards_path.read_text(encoding="utf-8"))
    assert set(reloaded.keys()) == set(cards.keys())
    assert reloaded["http://127.0.0.1:1234/v1|v1-model"]["_needs_recalibrate"] is True
    assert reloaded["http://127.0.0.1:1234/v1|v1-model"]["user_note"] == "keep my v1 note"
    assert reloaded["http://127.0.0.1:1234/v1|future-model"]["_needs_recalibrate"] is True
    assert "_needs_recalibrate" not in reloaded["http://127.0.0.1:1234/v1|valid-v2"]

    # Second call is idempotent
    res2 = migrations.migrate_calibration_cards(cards_path)
    assert res2["changed"] is False


# ---------------------------------------------------------------------------
# 6. WAL-consistent SQLite backup, permissions, crash & restart recovery
# ---------------------------------------------------------------------------

def test_wal_consistent_sqlite_backup_captures_uncheckpointed_wal(tmp_path):
    db = tmp_path / "wal_live.db"
    conn = sqlite3.connect(str(db))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, val TEXT)")
    conn.execute("INSERT INTO items VALUES (1, 'initial')")
    conn.commit()
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    # Now write a frame that stays in -wal (not checkpointed to main db file)
    conn.execute("PRAGMA wal_autocheckpoint=0")
    conn.execute("INSERT INTO items VALUES (2, 'wal_only_frame')")
    conn.commit()

    bak = tmp_path / "baks" / "wal_live.db.bak"
    try:
        migrations._sqlite_wal_backup(db, bak)
    finally:
        conn.close()

    assert bak.is_file()
    if os.name == "posix":
        assert stat.S_IMODE(bak.parent.stat().st_mode) == 0o700
        assert stat.S_IMODE(bak.stat().st_mode) == 0o600

    bconn = sqlite3.connect(str(bak))
    try:
        rows = bconn.execute("SELECT id, val FROM items ORDER BY id").fetchall()
        assert rows == [(1, "initial"), (2, "wal_only_frame")]
    finally:
        bconn.close()


@pytest.mark.parametrize("stage", ["after_backup", "before_replace", "after_replace"])
def test_interrupted_migration_recovers_idempotently_and_reopen_is_noop(
    tmp_path, monkeypatch, stage
):
    monkeypatch.setattr(config_mod, "USER_CONFIG", tmp_path / "home" / "config.toml")
    root = _make_legacy_json_workspace(tmp_path / f"proj_{stage}")

    with pytest.raises(migrations.MigrationError) as exc_info:
        migrations.migrate_legacy_json_index(root, simulate_failure_stage=stage)
    assert stage in str(exc_info.value)

    mig_dir = root / ".pedacito" / "migrations"
    journal = json.loads((mig_dir / "journal.json").read_text(encoding="utf-8"))
    if stage in ("after_backup", "before_replace"):
        assert not (root / ".pedacito" / "index.db").exists()
        assert (root / ".pedacito" / "index.json").is_file()
        assert journal["status"] in ("backed_up", "staged")
    else:
        assert (root / ".pedacito" / "index.db").is_file()
        assert (root / ".pedacito" / "index.json").is_file()
        assert journal["status"] == "replaced"

    # Restart recovery via detect_and_migrate_workspace
    res = migrations.detect_and_migrate_workspace(root)
    assert res.ok is True
    assert res.resumed_from_journal is True
    assert (root / ".pedacito" / "index.db").is_file()
    assert not (root / ".pedacito" / "index.json").exists()
    assert (root / "PLAN.md").read_text(encoding="utf-8") == "- [ ] Keep my authored plan\n"
    assert index_mod.Index.load(root) is not None

    journal_after = json.loads((mig_dir / "journal.json").read_text(encoding="utf-8"))
    assert journal_after["status"] == "committed"

    # Second reopen is a strict no-op
    res2 = migrations.detect_and_migrate_workspace(root)
    assert res2.ok is True
    assert res2.resumed_from_journal is False
    assert res2.changed is False
    assert res2.backups == []


def test_corrupt_sqlite_index_error_names_artifact_and_preserves_original(tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_CONFIG", tmp_path / "home" / "config.toml")
    root = tmp_path / "proj_corrupt"
    _write_file(root, "app.py", "x = 1\n")
    db_path = _write_file(root, ".pedacito/index.db", "not a sqlite database")

    with pytest.raises(migrations.MigrationError) as exc_info:
        migrations.detect_and_migrate_workspace(root)
    assert str(db_path) in str(exc_info.value)
    assert exc_info.value.artifact == str(db_path)
    # Original corrupt file left intact AND backed up with 0o600
    assert db_path.read_text(encoding="utf-8") == "not a sqlite database"
    bak = root / ".pedacito/migrations/backups/corrupt_index/index.db.corrupt"
    assert bak.is_file()
    if os.name == "posix":
        assert stat.S_IMODE(bak.stat().st_mode) == 0o600


# ---------------------------------------------------------------------------
# 7. Gate G2 Repair 2: fast no-op open (< 5 ms / < 25 ms @ 500 files),
#    0 PRAGMA quick_check calls, and 0 spurious backups on normal edits
# ---------------------------------------------------------------------------

class _CountingConnProxy:
    """Read-only proxy around sqlite3.Connection that counts PRAGMA quick_check calls."""

    def __init__(self, real_conn: sqlite3.Connection, counter: list[int]) -> None:
        self._real = real_conn
        self._counter = counter

    def execute(self, sql: str, *args, **kwargs):
        if "quick_check" in str(sql).lower():
            self._counter[0] += 1
        return self._real.execute(sql, *args, **kwargs)

    def close(self) -> None:
        return self._real.close()

    def __getattr__(self, name: str):
        return getattr(self._real, name)


def _count_backup_files(root: Path) -> list[Path]:
    bdir = root / ".pedacito" / "migrations" / "backups"
    if not bdir.exists():
        return []
    return [p for p in bdir.rglob("*") if p.is_file()]


def test_noop_open_and_normal_file_edits_create_zero_backups_and_zero_quick_checks(
    tmp_path, monkeypatch
):
    from types import SimpleNamespace
    from pedacito.cli import common as cli_mod
    from pedacito.gui import jobs as gui_jobs

    monkeypatch.setattr(config_mod, "USER_CONFIG", tmp_path / "home" / "config.toml")
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", tmp_path / "home" / "state")

    root = tmp_path / "proj_noop"
    _write_file(root, "a.py", "def alpha():\n    return 1\n")
    _write_file(root, "b.py", "def beta():\n    return 2\n")
    cfg = Config()
    cfg.log_events = False
    cfg.log_sessions = False
    idx = index_mod.build([str(root)], cfg, client=None, root=root, summarise=False, verbose=False)
    idx.save()
    with session_store.SessionStore(root) as sstore:
        sstore.create_session(title="Existing Session")

    qc_count = [0]
    orig_inspect = migrations._inspect_sqlite_readonly

    def wrapped_inspect(db_path: Path):
        conn, err = orig_inspect(db_path)
        if conn is None:
            return None, err
        return _CountingConnProxy(conn, qc_count), err

    monkeypatch.setattr(migrations, "_inspect_sqlite_readonly", wrapped_inspect)

    # Normal file edits: edit a.py, delete b.py, add c.py
    _write_file(root, "a.py", "def alpha_v2():\n    return 10\n")
    (root / "b.py").unlink()
    _write_file(root, "c.py", "def gamma():\n    return 3\n")

    # 1. Direct detect_and_migrate_workspace(refresh_index=False): 0 backups, 0 quick_check
    res = migrations.detect_and_migrate_workspace(root, cfg, refresh_index=False)
    assert res.ok is True
    assert res.changed is False
    assert res.backups == []
    assert qc_count[0] == 0
    assert _count_backup_files(root) == []

    # 2. cli_mod._get_index() after edits: refreshes disk changes, 0 backups, 0 quick_check
    args = SimpleNamespace(paths=[str(root)], root=str(root), no_gitignore=False, exclude=[], include=[])
    loaded = cli_mod._get_index(args, cfg, None, rebuild=False, summarise=False)
    assert loaded is not None
    assert "a.py" in loaded.files and "c.py" in loaded.files and "b.py" not in loaded.files
    assert loaded.find_symbol("alpha_v2")
    assert loaded.find_symbol("gamma")
    assert qc_count[0] == 0
    assert _count_backup_files(root) == []

    # 3. gui_jobs.open_project() after another edit: refreshes disk changes, 0 backups, 0 quick_check
    _write_file(root, "a.py", "def alpha_v3():\n    return 30\n")
    monkeypatch.setattr(gui_jobs, "_probe_server", lambda *_a, **_kw: None)
    monkeypatch.setattr(gui_jobs, "_sync_index_watcher", lambda *_a, **_kw: None)
    monkeypatch.setattr(gui_jobs, "remember_recent", lambda *_a, **_kw: None)
    monkeypatch.setattr(gui_jobs, "saved_thread_profile", lambda *_a, **_kw: "")
    monkeypatch.setattr(gui_jobs.cli_mod, "_config", lambda _args: cfg)
    monkeypatch.setattr(gui_jobs.cli_mod, "_root", lambda _args: root.resolve())
    prev_root = gui_jobs.STATE.root
    saved_common_config = cli_mod._config
    saved_common_root = cli_mod._root
    try:
        gui_jobs.open_project(str(root), "", announce=False)
        assert gui_jobs.STATE.idx is not None
        assert gui_jobs.STATE.idx.find_symbol("alpha_v3")
    finally:
        gui_jobs.STATE.root = prev_root
        gui_jobs.STATE.idx = None
        # `open_project`'s forwarded CLI calls ran `_sync_runtime_overrides`,
        # which copied the monkeypatched `_config`/`_root` into
        # `pedacito.cli.common`; restore those too, or later tests (e.g. the
        # 500-file budget test) refresh the wrong project root.
        cli_mod._config = saved_common_config
        cli_mod._root = saved_common_root
    assert qc_count[0] == 0
    assert _count_backup_files(root) == []


def _call_heavy_module_source(file_idx: int, num_funcs: int, calls_per_fn: int) -> str:
    """Synthetic call-heavy Python source (inlined to avoid importing Unix-only `resource`)."""
    lines = [
        f'"""Synthetic call-heavy module {file_idx}."""',
        "",
        "def _base_helper(v: int) -> int:",
        "    return v + 1",
        "",
    ]
    for fn_idx in range(num_funcs):
        lines.append(f"def fn_{file_idx}_{fn_idx}(x: int) -> int:")
        lines.append("    acc = x")
        for c_idx in range(calls_per_fn):
            lines.append(f"    acc = helper_call_{c_idx}(acc)")
        lines.append("    return _base_helper(acc)")
        lines.append("")
    return "\n".join(lines)


def test_populated_500_file_noop_open_and_one_edit_get_index_budget(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from pedacito.cli import common as cli_mod

    monkeypatch.setattr(config_mod, "USER_CONFIG", tmp_path / "home" / "config.toml")
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", tmp_path / "home" / "state")

    root = tmp_path / "proj_500"
    root.mkdir(parents=True, exist_ok=True)
    for i in range(505):
        (root / f"mod_{i:06d}.py").write_text(
            _call_heavy_module_source(i, 21, 5), encoding="utf-8"
        )

    cfg = Config()
    cfg.log_events = False
    cfg.log_sessions = False
    idx = index_mod.build([str(root)], cfg, client=None, root=root, summarise=False, verbose=False)
    idx.save()
    with session_store.SessionStore(root) as sstore:
        sstore.create_session(title="Scale Session")

    qc_count = [0]
    orig_inspect = migrations._inspect_sqlite_readonly

    def wrapped_inspect(db_path: Path):
        conn, err = orig_inspect(db_path)
        if conn is None:
            return None, err
        return _CountingConnProxy(conn, qc_count), err

    monkeypatch.setattr(migrations, "_inspect_sqlite_readonly", wrapped_inspect)

    # Measure no-op open check
    t0 = time.perf_counter()
    res = migrations.detect_and_migrate_workspace(root, cfg, refresh_index=False)
    noop_ms = (time.perf_counter() - t0) * 1000.0
    assert res.ok is True
    assert res.changed is False
    assert res.backups == []
    assert qc_count[0] == 0
    is_ci = bool(os.environ.get("CI") or os.environ.get("GITHUB_ACTIONS"))
    noop_budget_ms = 100.0 if is_ci else 25.0
    assert noop_ms < noop_budget_ms, (
        f"detect_and_migrate_workspace(refresh_index=False) took {noop_ms:.2f} ms "
        f"(budget {noop_budget_ms:.0f} ms)"
    )

    # Mutate 1 file and measure full _get_index() (migration check + Index.load + _refresh)
    (root / "mod_000000.py").write_text(
        _call_heavy_module_source(0, 21, 5)
        + "\ndef edited_once() -> int:\n    return helper_call_0(1)\n",
        encoding="utf-8",
    )
    args = SimpleNamespace(paths=[str(root)], root=str(root), no_gitignore=False, exclude=[], include=[])
    t1 = time.perf_counter()
    loaded = cli_mod._get_index(args, cfg, None, rebuild=False, summarise=False)
    get_index_ms = (time.perf_counter() - t1) * 1000.0
    assert loaded is not None
    assert loaded.find_symbol("edited_once")
    assert qc_count[0] == 0
    assert _count_backup_files(root) == []
    if is_ci:
        budget_ms = 4000.0 if sys.platform in ("win32", "darwin") else 1500.0
    elif os.environ.get("PYTEST_XDIST_WORKER"):
        budget_ms = 500.0
    else:
        budget_ms = 250.0
    assert get_index_ms < budget_ms, f"_get_index() after 1 edit took {get_index_ms:.2f} ms (budget {budget_ms:.0f} ms)"


def test_v081_missing_fk_index_still_upgrades_when_refresh_index_false(tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_CONFIG", tmp_path / "home" / "config.toml")
    root, db_path = _make_v081_sqlite_workspace(tmp_path / "proj_v081_fast")

    res = migrations.detect_and_migrate_workspace(root, refresh_index=False)
    assert res.ok is True
    assert res.changed is True
    assert res.backups
    assert _count_backup_files(root)
    conn = sqlite3.connect(str(db_path))
    try:
        idx_names = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
        }
        assert "idx_chunk_calls_chunk_id" in idx_names
    finally:
        conn.close()
