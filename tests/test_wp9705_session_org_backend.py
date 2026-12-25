"""WP-9705 Part A (Slice 5D): session-organization regression tests.

Covers the v0.9.6 schema v4 -> v5 additive migration (0600 pre-migration
backup, rollback on failure, idempotent reopen, read-only opens that never
mutate), clean title derivation (boilerplate/newlines/[REDACTED], never
truncating mid-path, meaningful fallbacks, auto-titles from the first user
turn), a 50+ session fixture across 4 projects with folders/tags/forks/
worktrees (grouped listing, filters, folder/tag CRUD, bulk actions, search
filters, <100 ms p95 search latency, zero cross-project leakage, read-only
listing that never creates `.pedacito/`), `.pedacito/` hygiene cleanup
(dry-run zero mutations; apply keeps dirty/active/linked worktrees), DB gc
dry-run byte stability, and the `/api/sessions` REST routes (grouped
listing, folder CRUD, per-session folder/tags/tag alias, bulk, search
filters, hygiene dry-run, gc default dry-run vs confirmed apply).
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import session_store as ss  # noqa: E402

DAY = 86400.0


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _db_bytes(db_path: Path) -> bytes:
    return db_path.read_bytes()


def _db_path(proj: Path) -> Path:
    return proj / ".pedacito" / "sessions.db"


def _snapshot_tree(root: Path) -> dict[str, str]:
    """Relative path -> sha1 of content for every file under `root`."""
    out: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        if path.is_file() and not path.is_symlink():
            out[str(path.relative_to(root))] = hashlib.sha1(
                path.read_bytes()).hexdigest()
    return out


def _make_old_session(store, title: str = "stale", days: int = 40):
    rec = store.create_session(title=title, mode="chat")
    old = time.time() - days * DAY
    with store._conn:
        store._conn.execute(
            "UPDATE sessions SET updated_at = ? WHERE session_id = ?",
            (old, rec.session_id))
    return rec


def _make_scratch(proj: Path, name: str, *, days: int = 10) -> Path:
    scratch = proj / ".pedacito" / "scratch"
    scratch.mkdir(parents=True, exist_ok=True)
    path = scratch / name
    path.write_text("log line\n", encoding="utf-8")
    old = time.time() - days * DAY
    os.utime(path, (old, old))
    return path


def _index_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    cols: set[str] = set()
    rows = conn.execute(f"PRAGMA index_list({table})").fetchall()
    for row in rows:
        name = str(row[1])
        for info in conn.execute(f"PRAGMA index_info({name})").fetchall():
            cols.add(str(info[2]))
    return cols


# --------------------------------------------------------------------------- #
# v4 (v0.9.6) database seeding
# --------------------------------------------------------------------------- #
_V4_DDL = """
CREATE TABLE schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE sessions (
    session_id TEXT PRIMARY KEY,
    project_root TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    mode TEXT NOT NULL DEFAULT 'chat',
    active_branch TEXT NOT NULL DEFAULT 'main',
    head_turn_id TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    pinned INTEGER NOT NULL DEFAULT 0,
    archived INTEGER NOT NULL DEFAULT 0,
    git_branch TEXT NOT NULL DEFAULT '',
    pr_url TEXT NOT NULL DEFAULT ''
);
CREATE TABLE branches (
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
CREATE TABLE turns (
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
CREATE INDEX idx_turns_session_branch ON turns(session_id, branch_name, seq);
CREATE INDEX idx_sessions_updated ON sessions(updated_at DESC);
CREATE TABLE compaction_archives (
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
CREATE TABLE hunk_revisions (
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
CREATE TABLE staged_reviews (
    session_id TEXT NOT NULL DEFAULT '',
    review_id TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'pending',
    record_version INTEGER NOT NULL DEFAULT 1,
    record_json TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL,
    decided_at REAL,
    PRIMARY KEY (session_id, review_id, revision)
);
"""

_V4_SEED = SimpleNamespace(
    parent="ses_v4_parent",
    empty="ses_v4_empty",
    redacted="ses_v4_redacted",
    worktree="ses_v4_worktree",
    turns=5,
)


def _seed_v4(proj: Path) -> SimpleNamespace:
    """Write a realistic v0.9.6 (schema_version 4) sessions.db by hand.

    Deliberately independent of the live schema so the migration test never
    depends on what version the store happens to ship at run time.
    """
    dot = proj / ".pedacito"
    dot.mkdir(parents=True, exist_ok=True)
    db = dot / "sessions.db"
    con = sqlite3.connect(str(db))
    try:
        con.executescript(_V4_DDL)
        try:
            con.executescript(
                "CREATE VIRTUAL TABLE turns_fts USING fts5("
                "session_id UNINDEXED, turn_id UNINDEXED, role UNINDEXED, "
                "content, tokenize='unicode61');")
        except sqlite3.OperationalError:
            pass  # no FTS5 in this build: the store degrades to LIKE
        now = 1_700_000_000.0
        con.execute(
            "INSERT INTO schema_meta(key, value) VALUES ('schema_version', '4')")
        s = _V4_SEED
        rows = [
            (s.parent, "Legacy parent task", "{}"),
            (s.empty, "", "{}"),
            (s.redacted, "Fix [REDACTED] login bug",
             json.dumps({"parent_store_id": s.parent})),
            (s.worktree, "Worktree legacy job", "{}"),
        ]
        for sid, title, meta in rows:
            con.execute(
                "INSERT INTO sessions(session_id, project_root, title, mode,"
                " active_branch, head_turn_id, created_at, updated_at,"
                " metadata_json, pinned, archived, git_branch, pr_url)"
                " VALUES (?, ?, ?, 'chat', 'main', NULL, ?, ?, ?, 0, 0, '', '')",
                (sid, str(proj), title, now, now, meta))
            con.execute(
                "INSERT INTO branches(session_id, branch_name, head_turn_id,"
                " parent_branch, fork_turn_id, summary, worktree_path,"
                " worktree_branch, created_at)"
                " VALUES (?, 'main', NULL, NULL, NULL, '', ?, '', ?)",
                (sid,
                 "/tmp/legacy/wt-x" if sid == s.worktree else "",
                 now))
        turns = [
            (s.parent, 1, "user", "legacy parent question about parsing"),
            (s.empty, 1, "user", "legacy empty title question about widgets"),
            (s.redacted, 1, "user", "redacted session question"),
            (s.redacted, 2, "assistant", "redacted session answer"),
            (s.worktree, 1, "user", "worktree job question"),
        ]
        for sid, seq, role, content in turns:
            con.execute(
                "INSERT INTO turns(turn_id, session_id, branch_name,"
                " parent_turn_id, seq, role, content, model, profile,"
                " checkpoint_id, tokens_in, tokens_out, cost_usd,"
                " created_at, metadata_json)"
                " VALUES (?, ?, 'main', NULL, ?, ?, ?, '', '', '', 0, 0,"
                " 0.0, ?, '{}')",
                (f"turn_{sid}_{seq}", sid, seq, role, content, now))
        con.commit()
    finally:
        con.close()
    return SimpleNamespace(db=db, **vars(s))


def _v4_state(db: Path) -> tuple[str, int, set[str]]:
    """(schema_version, session count, session column names) via raw sqlite."""
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        row = con.execute(
            "SELECT value FROM schema_meta WHERE key = 'schema_version'"
        ).fetchone()
        version = str(row[0]) if row else ""
        count = int(con.execute("SELECT COUNT(*) FROM sessions").fetchone()[0])
        cols = {str(r[1]) for r in
                con.execute("PRAGMA table_info(sessions)").fetchall()}
        return version, count, cols
    finally:
        con.close()


# --------------------------------------------------------------------------- #
# 1. v4 -> v5 migration
# --------------------------------------------------------------------------- #
def test_sc_schema_version_is_five():
    assert ss.SCHEMA_VERSION == 5


def test_v4_db_migrates_to_v5_additively(tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    seed = _seed_v4(proj)
    store = ss.SessionStore(proj)
    try:
        row = store._conn.execute(
            "SELECT value FROM schema_meta WHERE key = 'schema_version'"
        ).fetchone()
        assert row is not None and str(row[0]) == "5"
        cols = {str(r[1]) for r in
                store._conn.execute("PRAGMA table_info(sessions)").fetchall()}
        for name in ("folder_name", "tags_json", "parent_session_id",
                     "worktree_path", "worktree_status", "status_badge"):
            assert name in cols, f"missing additive column {name}"
        tables = {str(r[0]) for r in store._conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}
        assert "session_folders" in tables
        idx_cols = _index_columns(store._conn, "sessions")
        for name in ("folder_name", "parent_session_id", "worktree_path",
                     "status_badge"):
            assert name in idx_cols, f"no index covers {name}"
        # Existing sessions and turns are intact.
        assert store.get_session(seed.parent).title == "Legacy parent task"
        turn_rows = store._conn.execute(
            "SELECT content FROM turns ORDER BY turn_id").fetchall()
        assert len(turn_rows) == _V4_SEED.turns
        assert any("legacy parent question" in str(r[0]) for r in turn_rows)
        # SessionRecord exposes the additive v5 fields with sane defaults.
        rec = store.get_session(seed.parent)
        assert rec.folder_name == ""
        assert rec.folder == ""
        assert tuple(rec.tags) == ()
        assert rec.parent_session_id == ""
    finally:
        store.close()


def test_pre_migration_backup_is_private_and_valid_v4(tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    seed = _seed_v4(proj)
    store = ss.SessionStore(proj)
    store.close()
    bak = seed.db.with_name(seed.db.name + ".v4.bak")
    assert bak.exists(), f"pre-migration backup missing at {bak}"
    if os.name == "posix":
        mode = bak.stat().st_mode & 0o777
        assert mode == 0o600, f"backup mode {oct(mode)} != 0600"
    version, count, cols = _v4_state(bak)
    assert version == "4"
    assert count == 4
    assert "folder_name" not in cols


def test_v5_migration_is_idempotent_on_reopen(tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    seed = _seed_v4(proj)
    for _ in range(3):
        store = ss.SessionStore(proj)
        try:
            row = store._conn.execute(
                "SELECT value FROM schema_meta WHERE key = 'schema_version'"
            ).fetchone()
            assert str(row[0]) == "5"
            assert len(store.list_sessions(limit=50,
                                           include_archived=True)) == 4
        finally:
            store.close()
    # The backup survives repeated reopens.
    assert seed.db.with_name(seed.db.name + ".v4.bak").exists()


def test_v5_migration_backfills_parent_worktree_and_titles(tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    seed = _seed_v4(proj)
    store = ss.SessionStore(proj)
    try:
        empty = store.get_session(seed.empty)
        assert empty.title.strip(), "empty title not derived during migration"
        assert empty.title != "Session"
        assert "widget" in empty.title.lower()
        red = store.get_session(seed.redacted)
        assert "[REDACTED]" not in red.title
        assert red.title.strip()
        assert red.parent_session_id == seed.parent
        wt = store.get_session(seed.worktree)
        assert wt.worktree_path == "/tmp/legacy/wt-x"
    finally:
        store.close()


def test_failed_migration_restores_backup_and_reraises(tmp_path, monkeypatch):
    proj = tmp_path / "proj"
    proj.mkdir()
    seed = _seed_v4(proj)
    if not hasattr(ss.SessionStore, "_migrate"):
        pytest.skip("SessionStore._migrate helper no longer exists")

    def _boom(self, prev_version):
        raise sqlite3.OperationalError("simulated v5 DDL failure")

    monkeypatch.setattr(ss.SessionStore, "_migrate", _boom)
    with pytest.raises(sqlite3.OperationalError):
        ss.SessionStore(proj)
    # The database on disk is still the untouched v4 database.
    version, count, cols = _v4_state(seed.db)
    assert version == "4"
    assert count == 4
    assert "folder_name" not in cols
    tables = sqlite3.connect(
        f"file:{seed.db}?mode=ro", uri=True).execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    assert "session_folders" not in {str(r[0]) for r in tables}
    # A backup was taken before the failed DDL.
    bak = seed.db.with_name(seed.db.name + ".v4.bak")
    assert bak.exists()


def test_readonly_open_on_v4_db_never_mutates_or_migrates(tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    seed = _seed_v4(proj)
    before = _db_bytes(seed.db)
    with ss.SessionStore(proj, read_only=True) as store:
        assert store.missing is False
        recs = store.list_sessions(limit=50, include_archived=True)
        assert len(recs) == 4
        titles = {r.title for r in recs}
        assert "Legacy parent task" in titles
        for rec in recs:
            # Additive v5 fields are tolerated as defaults on a v4 DB.
            assert getattr(rec, "folder_name", "") == ""
            assert tuple(getattr(rec, "tags", ()) or ()) == ()
            assert getattr(rec, "parent_session_id", "") == ""
        store.search("legacy")  # must not raise on a v4 read-only store
    assert _db_bytes(seed.db) == before
    version, _, cols = _v4_state(seed.db)
    assert version == "4"
    assert "folder_name" not in cols


def test_readonly_open_never_creates_pedacito_dir(tmp_path):
    empty = tmp_path / "untouched"
    empty.mkdir()
    with ss.SessionStore(empty, read_only=True) as store:
        assert store.missing is True
        assert store.list_sessions(limit=10) == []
        assert store.search("anything") == []
    assert not (empty / ".pedacito").exists()


# --------------------------------------------------------------------------- #
# 2. Clean title derivation
# --------------------------------------------------------------------------- #
def test_clean_title_strips_redaction_markers_and_newlines():
    out = ss.clean_session_title("Fix [REDACTED] login\nbug   now")
    assert "[REDACTED]" not in out
    assert "\n" not in out and "\r" not in out
    assert out == "Fix login bug now"


def test_clean_title_never_cuts_inside_path_token():
    tok = "src/deeply/nested/path/module_with_long_name.py"
    text = f"investigate the failure in {tok} and then fix it"
    out = ss.clean_session_title(text, max_len=40)
    assert len(out) <= 40
    if tok in out:
        return  # whole token kept: fine
    for i in range(4, len(tok)):
        assert tok[:i] not in out, f"mid-path cut in {out!r}"


def test_clean_title_long_path_falls_back_to_basename():
    text = "/home/developer/projects/alpha/services/session_store_refactor.py"
    out = ss.clean_session_title(text, max_len=24)
    assert "/" not in out and "\\" not in out
    assert out.startswith("session_store")


def test_derive_title_falls_back_to_session():
    assert ss.derive_session_title("") == "Session"
    assert ss.derive_session_title("   \n  ") == "Session"
    assert ss.derive_session_title("[REDACTED]") == "Session"
    assert ss.derive_session_title("", fallback="Custom") == "Custom"
    assert ss.derive_session_title("[REDACTED]", fallback="Chat thread") \
        == "Chat thread"


def test_derive_title_strips_boilerplate_and_preserves_paths():
    out = ss.derive_session_title(
        "ORIGINAL USER GOAL: build the widget\n"
        "CURRENT TASK: refactor the parser now")
    assert "refactor the parser" in out
    assert "ORIGINAL USER GOAL" not in out
    assert ss.derive_session_title("edit src/main.py") == "edit src/main.py"
    out2 = ss.derive_session_title("word " * 30, max_len=20)
    assert len(out2) <= 20


def test_create_session_derives_title_from_metadata(tmp_path):
    with ss.SessionStore(tmp_path) as store:
        rec = store.create_session(title="",
                                   metadata={"task": "Ship the billing widget"})
        assert rec.title.strip() and rec.title != "Session"
        assert "widget" in rec.title.lower()
        rec2 = store.create_session(title="",
                                    metadata={"brief": "Audit deploy pipeline"})
        assert rec2.title.strip() and rec2.title != "Session"


def test_append_turn_derives_title_from_first_user_turn(tmp_path):
    with ss.SessionStore(tmp_path) as store:
        rec = store.create_session(title="", mode="chat")
        store.append_turn(rec.session_id, "user",
                          "please fix the login bug now")
        fresh = store.get_session(rec.session_id)
        assert fresh.title.strip() and fresh.title != "Session"
        assert "login" in fresh.title.lower()
        # A later user turn never overwrites the derived title.
        store.append_turn(rec.session_id, "user", "second unrelated message")
        assert store.get_session(rec.session_id).title == fresh.title
        # An explicit title is never touched.
        rec2 = store.create_session(title="Explicit Title")
        store.append_turn(rec2.session_id, "user", "something else entirely")
        assert store.get_session(rec2.session_id).title == "Explicit Title"
        # Assistant turns do not derive titles.
        rec3 = store.create_session(title="", mode="chat")
        store.append_turn(rec3.session_id, "assistant", "assistant chatter only")
        t3 = store.get_session(rec3.session_id).title
        assert "assistant chatter" not in t3.lower()


# --------------------------------------------------------------------------- #
# 3. Big fixture: 50+ sessions across 4 projects
# --------------------------------------------------------------------------- #
_TITLES = ["login bug hunt", "parser refactor", "docs pass", "api cleanup",
           "ui polish", "db migration", "net probe", "test hardening",
           "build cache", "deploy plan", "audit trail", "scan report",
           "fix flake", "review notes"]
_TOK = ["ALPHA", "BETA", "GAMMA", "DELTA"]
_PER_PROJECT = 14


@pytest.fixture(scope="module")
def big(tmp_path_factory):
    """4 projects x 14 sessions with folders/tags/forks/worktrees/pins."""
    roots: list[Path] = []
    ids: list[list[str]] = []
    stores: dict[int, ss.SessionStore] = {}
    for i in range(4):
        root = tmp_path_factory.mktemp(f"wp9705big{i}")
        store = ss.SessionStore(root)
        project_ids: list[str] = []
        for j in range(_PER_PROJECT):
            title = f"{_TOK[i]}{j:02d} {_TITLES[j]}"
            if j == 4:
                title = f"{_TOK[i]}04 zqzqtokens4 {_TITLES[j]}"
            meta = {"model": f"model-{i}x"} if j % 2 else {}
            rec = store.create_session(title=title, mode="chat",
                                       metadata=meta or None)
            project_ids.append(rec.session_id)
        for j, sid in enumerate(project_ids):
            if j % 3 == 0:
                store.set_folder(sid, "Work")
            elif j % 3 == 1:
                store.set_folder(sid, "Research")
            if j % 2 == 0:
                store.add_tags(sid, ["urgent"])
            if j % 5 == 0:
                store.add_tags(sid, ["backend"])
            if j % 7 == 0:
                store.add_tags(sid, ["docs"])
            if j in (1, 8):
                store.set_pinned(sid, True)
            if j in (12, 13):
                store.set_archived(sid, True)
            if j == 6:
                store.set_status_badge(sid, "failed")
            if j == 3:
                store.set_parent_session(sid, project_ids[2])
            if j == 10:
                store.set_worktree(
                    sid, str(root / ".pedacito" / "worktrees" / f"wt{i}a"),
                    status="active")
            if j == 11:
                store.set_worktree(
                    sid, str(root / ".pedacito" / "worktrees" / f"wt{i}b"),
                    status="dirty")
            store.append_turn(
                sid, "user", f"TKN{i}{j:02d} unique searchable content chunk",
                model=f"turnmodel-{i}" if j % 2 else "")
        roots.append(root)
        ids.append(project_ids)
        stores[i] = store
    yield SimpleNamespace(roots=roots, ids=ids, stores=stores)
    for store in stores.values():
        try:
            store.close()
        except Exception:
            pass


def test_group_sessions_folder_project_status_tag(big):
    records = big.stores[0].list_sessions(limit=100, include_archived=True)
    assert len(records) == _PER_PROJECT
    for mode in ("folder", "project", "status", "tag"):
        groups = ss.group_sessions(records, group_by=mode)
        assert groups, f"no groups for {mode}"
        for group in groups:
            assert isinstance(group, dict)
            assert isinstance(group.get("key", ""), str)
            assert str(group.get("label", "")).strip()
            assert isinstance(group.get("sessions", None), list)
    # folder grouping covers every session exactly once
    folder_groups = ss.group_sessions(records, group_by="folder")
    seen = [r.session_id for g in folder_groups for r in g["sessions"]]
    assert sorted(seen) == sorted(r.session_id for r in records)
    keys = {g["key"] for g in folder_groups}
    assert {"Work", "Research", ""} <= keys
    # project grouping: one group for this single-project store
    project_groups = ss.group_sessions(records, group_by="project")
    assert len(project_groups) == 1
    assert len(project_groups[0]["sessions"]) == _PER_PROJECT
    # tag grouping: the urgent tag holds the even-index sessions
    tag_groups = {g["key"]: g for g in
                  ss.group_sessions(records, group_by="tag")}
    urgent_ids = {big.ids[0][j] for j in range(_PER_PROJECT) if j % 2 == 0}
    assert {r.session_id for r in tag_groups["urgent"]["sessions"]} \
        == urgent_ids


def test_status_grouping_order_and_membership(big):
    records = big.stores[0].list_sessions(limit=100, include_archived=True)
    groups = ss.group_sessions(records, group_by="status")
    labels = [g["label"] for g in groups]
    keys = [g["key"] for g in groups]
    assert set(labels) <= {"Pinned", "Needs Attention", "Active", "Archived"}
    assert {"Pinned", "Needs Attention", "Active", "Archived"} <= set(labels)
    # Pinned first, Archived last, Needs Attention ahead of Active.
    assert labels.index("Pinned") < labels.index("Active")
    assert labels.index("Active") < labels.index("Archived")
    assert labels.index("Needs Attention") < labels.index("Active")
    # Keys are stable slugs for the same four buckets.
    assert set(keys) <= {"pinned", "needs_attention", "active", "archived"}
    by_label = {g["label"]: {r.session_id for r in g["sessions"]}
                for g in groups}
    ids = big.ids[0]
    assert by_label["Pinned"] == {ids[1], ids[8]}
    assert by_label["Archived"] == {ids[12], ids[13]}
    # j=6 carries a failure badge and j=11 a dirty worktree: both need
    # attention; nothing appears in two status groups.
    assert by_label["Needs Attention"] == {ids[6], ids[11]}
    all_seen = [sid for group in by_label.values() for sid in group]
    assert len(all_seen) == len(set(all_seen)) == _PER_PROJECT


def test_list_sessions_v5_filters(big):
    store = big.stores[0]
    ids = big.ids[0]
    work = store.list_sessions(limit=100, folder="Work")
    assert work and all(r.folder_name == "Work" for r in work)
    assert {r.session_id for r in work} == {ids[0], ids[3], ids[6], ids[9]}
    research = store.list_sessions(limit=100, folder="Research")
    assert {r.session_id for r in research} == \
        {ids[1], ids[4], ids[7], ids[10]}
    unfiled = store.list_sessions(limit=100, folder="")
    assert {r.session_id for r in unfiled} == {ids[2], ids[5], ids[8],
                                               ids[11]}
    urgent = store.list_sessions(limit=100, tag="urgent")
    assert urgent and all("urgent" in r.tags for r in urgent)
    assert len(urgent) == 6  # even j, minus archived j=12
    model = store.list_sessions(limit=100, model="turnmodel-0")
    assert {r.session_id for r in model} == \
        {ids[j] for j in (1, 3, 5, 7, 9, 11)}
    children = store.list_sessions(limit=100, parent_session_id=ids[2])
    assert [r.session_id for r in children] == [ids[3]]
    assert children[0].parent_session_id == ids[2]


def test_folder_crud_and_set_folder(tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    with ss.SessionStore(proj) as store:
        rec = store.create_session(title="folder job")
        assert store.create_folder("Ops") is not False
        assert "Ops" in store.list_folders()
        counts = {d["name"]: d["count"] for d in store.folder_counts()}
        assert counts.get("Ops") == 0
        store.set_folder(rec.session_id, "Ops")
        fresh = store.get_session(rec.session_id)
        assert fresh.folder_name == "Ops"
        assert fresh.folder == "Ops"
        counts = {d["name"]: d["count"] for d in store.folder_counts()}
        assert counts["Ops"] == 1
        assert store.rename_folder("Ops", "Operations") is True
        names = store.list_folders()
        assert "Operations" in names and "Ops" not in names
        assert store.get_session(rec.session_id).folder_name == "Operations"
        assert store.delete_folder("Operations") is True
        assert "Operations" not in store.list_folders()
        assert store.get_session(rec.session_id).folder_name == ""
        # An empty folder persists for CRUD even without sessions.
        assert store.create_folder("EmptyFolder") is not False
        assert "EmptyFolder" in store.list_folders()
        # Empty string clears the folder.
        store.set_folder(rec.session_id, "Work")
        assert store.get_session(rec.session_id).folder_name == "Work"
        store.set_folder(rec.session_id, "")
        assert store.get_session(rec.session_id).folder_name == ""


def test_tag_normalization_add_remove_set(tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    with ss.SessionStore(proj) as store:
        rec = store.create_session(title="tag job")
        store.add_tags(rec.session_id, [" urgent ", "urgent", "backend"])
        tags = store.get_session(rec.session_id).tags
        assert isinstance(tags, tuple)
        assert set(tags) == {"urgent", "backend"}
        store.remove_tags(rec.session_id, ["backend"])
        assert set(store.get_session(rec.session_id).tags) == {"urgent"}
        store.set_tags(rec.session_id, ["alpha"])
        assert tuple(store.get_session(rec.session_id).tags) == ("alpha",)


def test_bulk_action_summary_and_effects(tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    with ss.SessionStore(proj) as store:
        s1 = store.create_session(title="bulk one")
        s2 = store.create_session(title="bulk two")
        s3 = store.create_session(title="bulk three")
        summary = store.bulk_action([s1.session_id, s2.session_id], "archive")
        assert isinstance(summary, dict)
        assert summary.get("ok") is True
        assert store.get_session(s1.session_id).archived is True
        assert store.get_session(s2.session_id).archived is True
        summary = store.bulk_action([s3.session_id], "pin")
        assert isinstance(summary, dict)
        assert store.get_session(s3.session_id).pinned is True
        summary = store.bulk_action([s3.session_id], "folder", folder="Box")
        assert isinstance(summary, dict)
        assert store.get_session(s3.session_id).folder_name == "Box"
        summary = store.bulk_action([s3.session_id], "tag", tags=["t1"])
        assert "t1" in store.get_session(s3.session_id).tags
        summary = store.bulk_action([s3.session_id], "untag", tags=["t1"])
        assert "t1" not in store.get_session(s3.session_id).tags
        summary = store.bulk_action([s3.session_id], "delete")
        assert isinstance(summary, dict)
        assert store.get_session(s3.session_id) is None
        with pytest.raises(ValueError):
            store.bulk_action([s1.session_id], "bogus-action")


def test_session_stats_turn_count_model_badges(tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    with ss.SessionStore(proj) as store:
        rec = store.create_session(title="stats job",
                                   metadata={"model": "meta-model"})
        store.append_turn(rec.session_id, "user", "hello", model="")
        store.append_turn(rec.session_id, "assistant", "hi",
                          model="turn-model")
        store.set_worktree(rec.session_id, "/tmp/wt-stats", status="active")
        store.set_status_badge(rec.session_id, "failed")
        stats = store.session_stats([rec.session_id])
        assert rec.session_id in stats
        st = stats[rec.session_id]
        assert st["turn_count"] == 2
        assert st["model"] == "turn-model"
        assert st["worktree_status"] == "active"
        assert st["status_badge"] == "failed"
        # Metadata-only model fallback.
        rec2 = store.create_session(title="meta only",
                                    metadata={"model": "meta-only-model"})
        stats2 = store.session_stats([rec2.session_id])
        assert stats2[rec2.session_id]["model"] == "meta-only-model"


def test_search_title_folder_tag_model_filters_and_hit_fields(big):
    store = big.stores[0]
    ids = big.ids[0]
    # FTS content match with additive SearchHit fields.
    hits = store.search("TKN006", limit=50)
    assert hits
    hit = next(h for h in hits if h.session_id == ids[6])
    assert hit.folder_name == "Work"
    assert "urgent" in tuple(hit.tags)
    assert hit.status_badge == "failed"
    assert hit.parent_session_id == ""
    for field in ("folder_name", "tags", "model", "parent_session_id",
                  "worktree_path", "worktree_status", "status_badge"):
        assert hasattr(hit, field), f"SearchHit missing {field}"
    # Fork linkage shows up on the child's hit.
    child_hits = store.search("TKN003", limit=50)
    child = next(h for h in child_hits if h.session_id == ids[3])
    assert child.parent_session_id == ids[2]
    # Worktree linkage.
    wt_hits = store.search("TKN010", limit=50)
    wt = next(h for h in wt_hits if h.session_id == ids[10])
    assert wt.worktree_path.endswith("wt0a")
    assert wt.worktree_status == "active"
    # Title-only match (the token lives only in the title).
    title_hits = store.search("zqzqtokens4", limit=50)
    assert any(h.session_id == ids[4] for h in title_hits)
    # Filters.
    unique = store.search("unique", limit=200)
    assert unique
    assert all(h.folder_name == "Work"
               for h in store.search("unique", folder="Work", limit=200))
    tagged = store.search("unique", tag="urgent", limit=200)
    assert tagged and all("urgent" in tuple(h.tags) for h in tagged)
    modeled = store.search("unique", model="turnmodel-0", limit=200)
    assert modeled
    assert all(h.session_id in {ids[j] for j in range(_PER_PROJECT)
                                if j % 2} for h in modeled)
    # Unfiled sentinel filter.
    unfiled_hits = store.search("unique", folder="", limit=200)
    assert all(h.folder_name == "" for h in unfiled_hits)


def test_search_latency_p95_under_100ms(big):
    store0, store1 = big.stores[0], big.stores[1]
    queries = ([f"TKN0{j:02d}" for j in range(12)]
               + [f"TKN1{j:02d}" for j in range(9)])
    assert len(queries) >= 20
    # Warm-up: page cache, FTS prepared statements, plan cache.
    for q in queries[:3]:
        store = store0 if q.startswith("TKN0") else store1
        assert store.search(q, limit=50)
    times: list[float] = []
    for q in queries:
        store = store0 if q.startswith("TKN0") else store1
        start = time.perf_counter()
        hits = store.search(q, limit=50)
        times.append(time.perf_counter() - start)
        assert hits, f"search {q!r} returned nothing"
    ordered = sorted(times)
    p95 = ordered[int(0.95 * (len(ordered) - 1))]
    assert p95 < 0.10, (
        f"search p95 {p95 * 1000:.1f} ms exceeds 100 ms on 50+ sessions "
        f"(max {ordered[-1] * 1000:.1f} ms)")


def test_zero_cross_project_leakage_in_default_scope(big):
    root0 = big.roots[0]
    store0 = big.stores[0]
    # A token seeded only in project 1 must never surface from project 0.
    assert store0.search("TKN105", limit=50) == []
    assert store0.search("DELTA05", limit=50) == []
    for rec in store0.list_sessions(limit=100, include_archived=True):
        assert Path(rec.project_root) == root0
    # And the other direction.
    assert big.stores[3].search("TKN005", limit=50) == []


# --------------------------------------------------------------------------- #
# 4. Hygiene cleanup + gc dry-run byte stability
# --------------------------------------------------------------------------- #
def test_gc_dry_run_does_not_mutate_db_bytes(big):
    db = _db_path(big.roots[0])
    before = _db_bytes(db)
    report = big.stores[0].gc(dry_run=True)
    assert report.dry_run is True
    assert _db_bytes(db) == before


def _seed_hygiene(proj: Path, *, git_available: bool):
    dot = proj / ".pedacito"
    with ss.SessionStore(proj) as store:
        linked = store.create_session(title="linked job")
        store.set_worktree(linked.session_id,
                           str(dot / "worktrees" / "linkedw"),
                           status="active")
        store.create_folder("Hygiene")
    (dot / "worktrees" / "linkedw").mkdir(parents=True)
    (dot / "worktrees" / "linkedw" / "keep.txt").write_text("keep me\n",
                                                             encoding="utf-8")
    (dot / "worktrees" / "orphan").mkdir(parents=True)
    (dot / "worktrees" / "orphan" / "junk.txt").write_text("x" * 200,
                                                           encoding="utf-8")
    dirty_ok = False
    if git_available:
        dirtyw = dot / "worktrees" / "dirtyonly"
        dirtyw.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(dirtyw)], check=True,
                       capture_output=True)
        (dirtyw / "untracked.txt").write_text("dirty\n", encoding="utf-8")
        dirty_ok = True
    old_log = _make_scratch(proj, "old.log", days=10)
    fresh_log = _make_scratch(proj, "fresh.log", days=0)
    return SimpleNamespace(linked=linked, old_log=old_log,
                           fresh_log=fresh_log, dirty_ok=dirty_ok)


def test_hygiene_dry_run_reports_without_mutating(tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    seeded = _seed_hygiene(proj, git_available=bool(shutil.which("git")))
    before = _snapshot_tree(proj)
    report = ss.hygiene_cleanup(proj, dry_run=True)
    assert report["dry_run"] is True
    assert isinstance(report["candidates"], list)
    for key in ("worktrees_removed", "worktrees_kept", "artifacts_removed",
                "bytes_freed"):
        assert key in report
    # The dry run counted real work but changed nothing on disk.
    assert report["artifacts_removed"] >= 1
    assert report["worktrees_removed"] >= 1
    assert report["worktrees_kept"] >= 2
    assert _snapshot_tree(proj) == before
    assert seeded.old_log.exists()
    assert (proj / ".pedacito" / "worktrees" / "orphan").exists()


def test_hygiene_apply_removes_orphans_keeps_linked_and_dirty(tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    git_available = bool(shutil.which("git"))
    seeded = _seed_hygiene(proj, git_available=git_available)
    # Symlink escape: never followed, target outside the project survives.
    outside = tmp_path / "outside-secret.log"
    outside.write_text("must survive\n", encoding="utf-8")
    scratch = proj / ".pedacito" / "scratch"
    link = scratch / "escape.log"
    symlink_ok = False
    try:
        link.symlink_to(outside)
        old = time.time() - 10 * DAY
        os.utime(outside, (old, old))
        symlink_ok = True
    except (OSError, NotImplementedError):
        pass
    report = ss.hygiene_cleanup(proj, dry_run=False)
    assert report["dry_run"] is False
    assert not seeded.old_log.exists()
    assert seeded.fresh_log.exists()
    assert not (proj / ".pedacito" / "worktrees" / "orphan").exists()
    assert (proj / ".pedacito" / "worktrees" / "linkedw").exists()
    if git_available:
        assert (proj / ".pedacito" / "worktrees" / "dirtyonly").exists()
    kept_reasons = {c.get("reason") for c in report["candidates"]
                    if c.get("action") == "keep"}
    assert "linked_session" in kept_reasons
    if git_available:
        assert "dirty" in kept_reasons
    if symlink_ok:
        assert outside.exists()
        assert link.exists()


# --------------------------------------------------------------------------- #
# 5. REST routes (/api/sessions)
# --------------------------------------------------------------------------- #
def _gui():
    from pedacito.gui import server as gui_server
    return gui_server


def _rest(proj: Path, monkeypatch):
    gui_server = _gui()
    monkeypatch.setattr(gui_server, "_project_root", lambda: proj)
    return gui_server


def test_rest_list_with_group_returns_groups(big, monkeypatch):
    root = big.roots[0]
    gui_server = _rest(root, monkeypatch)
    code, body = gui_server._sessions_route(
        "GET", "/api/sessions", {"group": ["folder"]}, None)
    assert code == 200 and body["ok"] is True
    assert body.get("group_by") == "folder"
    groups = body["groups"]
    assert isinstance(groups, list) and groups
    flat_ids = {s["session_id"] for s in body["sessions"]}
    total = 0
    for group in groups:
        for key in ("key", "label", "count", "sessions"):
            assert key in group
        assert group["count"] == len(group["sessions"])
        total += group["count"]
        assert {s["session_id"] for s in group["sessions"]} <= flat_ids
    # Default listing excludes archived sessions.
    assert total == body["count"] == 12
    keys = {g["key"] for g in groups}
    assert {"Work", "Research", ""} <= keys


def test_rest_grouped_endpoint_defaults_to_folder(big, monkeypatch):
    gui_server = _rest(big.roots[0], monkeypatch)
    code, body = gui_server._sessions_route(
        "GET", "/api/sessions/grouped", {}, None)
    assert code == 200 and body["ok"] is True
    assert body.get("group_by") == "folder"
    assert body["groups"]
    assert body["sessions"]


def test_rest_summary_additive_fields(big, monkeypatch):
    gui_server = _rest(big.roots[0], monkeypatch)
    code, body = gui_server._sessions_route(
        "GET", "/api/sessions", {"include_archived": ["1"]}, None)
    assert code == 200
    assert body["sessions"]
    first = body["sessions"][0]
    for key in ("pinned", "archived", "git_branch", "pr_url"):
        assert key in first
    for key in ("folder", "folder_name", "tags", "parent_session_id",
                "worktree_path", "worktree_status", "status_badge",
                "turn_count", "model"):
        assert key in first, f"summary missing {key}"
    assert isinstance(first["tags"], list)


def test_rest_folders_get_and_crud(tmp_path, monkeypatch):
    proj = tmp_path / "proj"
    proj.mkdir()
    with ss.SessionStore(proj) as store:
        rec = store.create_session(title="folder rest job")
        sid = rec.session_id
    gui_server = _rest(proj, monkeypatch)
    code, body = gui_server._sessions_route(
        "POST", "/api/sessions/folders", {}, {"action": "create",
                                              "name": "Ops"})
    assert code == 200 and body["ok"] is True
    code, body = gui_server._sessions_route("GET", "/api/sessions/folders",
                                            {}, None)
    assert code == 200 and body["ok"] is True
    names = {f["name"]: f["count"] for f in body["folders"]}
    assert names.get("Ops") == 0
    assert body["count"] == len(body["folders"])
    # Move the session into the folder via the per-session route.
    code, body = gui_server._sessions_route(
        "POST", f"/api/sessions/{sid}/folder", {}, {"folder": "Ops"})
    assert code == 200 and body["ok"] is True
    code, body = gui_server._sessions_route("GET", "/api/sessions/folders",
                                            {}, None)
    names = {f["name"]: f["count"] for f in body["folders"]}
    assert names.get("Ops") == 1
    # Rename keeps sessions attached.
    code, body = gui_server._sessions_route(
        "POST", "/api/sessions/folders", {},
        {"action": "rename", "name": "Ops", "new_name": "Operations"})
    assert code == 200 and body["ok"] is True
    with ss.SessionStore(proj) as store:
        assert store.get_session(sid).folder_name == "Operations"
    # Delete clears the folder on its sessions.
    code, body = gui_server._sessions_route(
        "POST", "/api/sessions/folders", {},
        {"action": "delete", "name": "Operations"})
    assert code == 200 and body["ok"] is True
    with ss.SessionStore(proj) as store:
        assert store.get_session(sid).folder_name == ""
    code, body = gui_server._sessions_route(
        "POST", "/api/sessions/folders", {}, {"action": "list"})
    assert code == 200 and body["ok"] is True


def test_rest_session_folder_set_and_clear(tmp_path, monkeypatch):
    proj = tmp_path / "proj"
    proj.mkdir()
    with ss.SessionStore(proj) as store:
        rec = store.create_session(title="folder set job")
        sid = rec.session_id
    gui_server = _rest(proj, monkeypatch)
    code, body = gui_server._sessions_route(
        "POST", f"/api/sessions/{sid}/folder", {}, {"folder": "Work"})
    assert code == 200 and body["ok"] is True
    assert body["session"]["folder_name"] == "Work"
    code, body = gui_server._sessions_route(
        "POST", f"/api/sessions/{sid}/folder", {}, {"folder_name": ""})
    assert code == 200 and body["ok"] is True
    with ss.SessionStore(proj) as store:
        assert store.get_session(sid).folder_name == ""
    code, body = gui_server._sessions_route(
        "POST", "/api/sessions/nope/folder", {}, {"folder": "Work"})
    assert code == 404 and body["ok"] is False


def test_rest_tags_add_remove_and_set(tmp_path, monkeypatch):
    proj = tmp_path / "proj"
    proj.mkdir()
    with ss.SessionStore(proj) as store:
        rec = store.create_session(title="tags rest job")
        sid = rec.session_id
    gui_server = _rest(proj, monkeypatch)
    code, body = gui_server._sessions_route(
        "POST", f"/api/sessions/{sid}/tags", {}, {"add": ["a", "b"]})
    assert code == 200 and body["ok"] is True
    assert set(body["session"]["tags"]) == {"a", "b"}
    code, body = gui_server._sessions_route(
        "POST", f"/api/sessions/{sid}/tags", {}, {"remove": ["a"]})
    assert code == 200 and body["ok"] is True
    assert set(body["session"]["tags"]) == {"b"}
    code, body = gui_server._sessions_route(
        "POST", f"/api/sessions/{sid}/tags", {}, {"tags": ["c", "d"]})
    assert code == 200 and body["ok"] is True
    with ss.SessionStore(proj) as store:
        assert set(store.get_session(sid).tags) == {"c", "d"}


def test_rest_tag_alias_add_and_rm(tmp_path, monkeypatch):
    proj = tmp_path / "proj"
    proj.mkdir()
    with ss.SessionStore(proj) as store:
        rec = store.create_session(title="tag alias job")
        sid = rec.session_id
    gui_server = _rest(proj, monkeypatch)
    code, body = gui_server._sessions_route(
        "POST", f"/api/sessions/{sid}/tag", {}, {"action": "add",
                                                 "tag": "alpha"})
    assert code == 200 and body["ok"] is True
    with ss.SessionStore(proj) as store:
        assert "alpha" in store.get_session(sid).tags
    code, body = gui_server._sessions_route(
        "POST", f"/api/sessions/{sid}/tag", {}, {"action": "rm",
                                                 "tag": "alpha"})
    assert code == 200 and body["ok"] is True
    with ss.SessionStore(proj) as store:
        assert "alpha" not in store.get_session(sid).tags


def test_rest_bulk_archive_and_delete(tmp_path, monkeypatch):
    proj = tmp_path / "proj"
    proj.mkdir()
    with ss.SessionStore(proj) as store:
        s1 = store.create_session(title="bulk rest one")
        s2 = store.create_session(title="bulk rest two")
        s3 = store.create_session(title="bulk rest three")
    gui_server = _rest(proj, monkeypatch)
    code, body = gui_server._sessions_route(
        "POST", "/api/sessions/bulk", {},
        {"action": "archive", "session_ids": [s1.session_id,
                                              s2.session_id]})
    assert code == 200 and body["ok"] is True
    with ss.SessionStore(proj) as store:
        assert store.get_session(s1.session_id).archived is True
        assert store.get_session(s2.session_id).archived is True
    code, body = gui_server._sessions_route(
        "POST", "/api/sessions/bulk", {},
        {"action": "delete", "session_ids": [s3.session_id]})
    assert code == 200 and body["ok"] is True
    with ss.SessionStore(proj) as store:
        assert store.get_session(s3.session_id) is None
    # Unknown ids are reported, never fatal.
    code, body = gui_server._sessions_route(
        "POST", "/api/sessions/bulk", {},
        {"action": "archive", "session_ids": ["does-not-exist"]})
    assert code in (200, 400)
    if code == 200:
        assert body.get("ok") is True
        assert body.get("updated", body.get("count", 0)) == 0


def test_rest_search_filters_and_zero_cross_project(big, monkeypatch):
    root0 = big.roots[0]
    gui_server = _rest(root0, monkeypatch)
    code, body = gui_server._sessions_route(
        "GET", "/api/sessions/search", {"q": ["unique"],
                                        "folder": ["Work"]}, None)
    assert code == 200 and body["ok"] is True
    assert body["hits"]
    assert all(h["folder_name"] == "Work" for h in body["hits"])
    code, body = gui_server._sessions_route(
        "GET", "/api/sessions/search", {"q": ["unique"],
                                        "tag": ["urgent"]}, None)
    assert code == 200
    assert all("urgent" in h["tags"] for h in body["hits"])
    code, body = gui_server._sessions_route(
        "GET", "/api/sessions/search", {"q": ["zqzqtokens4"]}, None)
    assert code == 200
    ids4 = {big.ids[0][4]}
    assert {h["session_id"] for h in body["hits"]} == ids4
    # Default scope repo => zero cross-project leakage.
    code, body = gui_server._sessions_route(
        "GET", "/api/sessions/search", {"q": ["TKN105"]}, None)
    assert code == 200
    assert body["hits"] == []
    # Hits carry the additive v5 fields.
    code, body = gui_server._sessions_route(
        "GET", "/api/sessions/search", {"q": ["TKN006"]}, None)
    hit = body["hits"][0]
    for key in ("folder", "folder_name", "tags", "model",
                "parent_session_id", "worktree_path", "worktree_status",
                "status_badge", "turn_count"):
        assert key in hit, f"search hit missing {key}"


def test_rest_hygiene_get_dry_run_zero_mutations(tmp_path, monkeypatch):
    proj = tmp_path / "proj"
    proj.mkdir()
    _seed_hygiene(proj, git_available=False)
    before = _snapshot_tree(proj)
    gui_server = _rest(proj, monkeypatch)
    code, body = gui_server._sessions_route(
        "GET", "/api/sessions/hygiene", {"dry_run": ["1"]}, None)
    assert code == 200 and body["ok"] is True
    assert body["dry_run"] is True
    assert _snapshot_tree(proj) == before


def test_rest_gc_default_dry_run_then_confirmed_apply(tmp_path, monkeypatch):
    proj = tmp_path / "proj"
    proj.mkdir()
    with ss.SessionStore(proj) as store:
        stale = _make_old_session(store, title="stale rest job")
        fresh = store.create_session(title="fresh rest job")
        stale_id = stale.session_id
    old_log = _make_scratch(proj, "gc-old.log", days=10)
    gui_server = _rest(proj, monkeypatch)
    db = _db_path(proj)
    before = _db_bytes(db)
    # Default (empty body): dry run, no mutations.
    code, body = gui_server._sessions_route("POST", "/api/sessions/gc", {},
                                            {})
    assert code == 200 and body["ok"] is True
    assert body["dry_run"] is True
    # Explicit dry_run False without confirm: still a dry run.
    code, body = gui_server._sessions_route(
        "POST", "/api/sessions/gc", {}, {"dry_run": False})
    assert code == 200 and body["ok"] is True
    assert body["dry_run"] is True
    assert _db_bytes(db) == before
    assert old_log.exists()
    with ss.SessionStore(proj) as store:
        assert store.get_session(stale_id).archived is False
    # Confirmed apply: gc + hygiene actually run.
    code, body = gui_server._sessions_route(
        "POST", "/api/sessions/gc", {}, {"dry_run": False, "confirm": True})
    assert code == 200 and body["ok"] is True
    assert body["dry_run"] is False
    with ss.SessionStore(proj) as store:
        assert store.get_session(stale_id).archived is True
        assert store.get_session(fresh.session_id).archived is False
    assert not old_log.exists()


def test_rest_gc_apply_flag_applies(tmp_path, monkeypatch):
    proj = tmp_path / "proj"
    proj.mkdir()
    with ss.SessionStore(proj) as store:
        stale = _make_old_session(store, title="stale apply job")
        stale_id = stale.session_id
    gui_server = _rest(proj, monkeypatch)
    code, body = gui_server._sessions_route(
        "POST", "/api/sessions/gc", {}, {"apply": True})
    assert code == 200 and body["ok"] is True
    assert body["dry_run"] is False
    with ss.SessionStore(proj) as store:
        assert store.get_session(stale_id).archived is True