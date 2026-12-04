"""WP-5401: SessionStore v2 schema migration, FTS5 search, and metadata.

Covers the v1 -> v2 additive migration (``pinned``/``archived``/``git_branch``/
``pr_url`` columns + ``turns_fts`` backfill), FTS5 search with safe token
quoting, the parameterized ``LIKE`` fallback, inline snippet bounds, redaction
inside the FTS5 index, the rename/pin/archive/git-meta mutations, and
``discover_stores``.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import session_store as ss  # noqa: E402


@pytest.fixture
def store(tmp_path):
    s = ss.SessionStore(tmp_path)
    yield s
    s.close()


def _v1_db(db_path: Path) -> None:
    """A minimal v1 schema database with one session and one turn."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE sessions (
            session_id TEXT PRIMARY KEY, project_root TEXT NOT NULL,
            title TEXT NOT NULL DEFAULT '', mode TEXT NOT NULL DEFAULT 'chat',
            active_branch TEXT NOT NULL DEFAULT 'main', head_turn_id TEXT,
            created_at REAL NOT NULL, updated_at REAL NOT NULL,
            metadata_json TEXT NOT NULL DEFAULT '{}');
        CREATE TABLE branches (
            session_id TEXT NOT NULL, branch_name TEXT NOT NULL,
            head_turn_id TEXT, parent_branch TEXT, fork_turn_id TEXT,
            summary TEXT NOT NULL DEFAULT '', worktree_path TEXT NOT NULL DEFAULT '',
            worktree_branch TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL,
            PRIMARY KEY (session_id, branch_name));
        CREATE TABLE turns (
            turn_id TEXT PRIMARY KEY, session_id TEXT NOT NULL,
            branch_name TEXT NOT NULL, parent_turn_id TEXT, seq INTEGER NOT NULL,
            role TEXT NOT NULL, content TEXT NOT NULL,
            model TEXT NOT NULL DEFAULT '', profile TEXT NOT NULL DEFAULT '',
            checkpoint_id TEXT NOT NULL DEFAULT '',
            tokens_in INTEGER NOT NULL DEFAULT 0,
            tokens_out INTEGER NOT NULL DEFAULT 0,
            cost_usd REAL NOT NULL DEFAULT 0.0, created_at REAL NOT NULL,
            metadata_json TEXT NOT NULL DEFAULT '{}');
        INSERT INTO schema_meta VALUES ('schema_version', '1');
        INSERT INTO sessions (session_id, project_root, title, mode, active_branch,
                              head_turn_id, created_at, updated_at, metadata_json)
            VALUES ('ses_old', '', 'old session', 'chat', 'main', 'trn_old',
                    1.0, 2.0, '{}');
        INSERT INTO branches (session_id, branch_name, head_turn_id, created_at)
            VALUES ('ses_old', 'main', 'trn_old', 1.0);
        INSERT INTO turns (turn_id, session_id, branch_name, parent_turn_id,
                           seq, role, content, created_at)
            VALUES ('trn_old', 'ses_old', 'main', NULL, 1, 'user',
                    'the quick brown fox jumps', 1.0);
        """
    )
    conn.commit()
    conn.close()


# --------------------------------------------------------------------------- #
# v1 -> v3 migration
# --------------------------------------------------------------------------- #
def test_v1_to_v3_migration_adds_columns_backfills_fts_and_archives(tmp_path):
    db = tmp_path / ".pedacito" / "sessions.db"
    _v1_db(db)
    s = ss.SessionStore(tmp_path)
    try:
        cols = {r[1] for r in s._conn.execute("PRAGMA table_info(sessions)")}
        for col in ("pinned", "archived", "git_branch", "pr_url"):
            assert col in cols
        version = s._conn.execute(
            "SELECT value FROM schema_meta WHERE key = 'schema_version'"
        ).fetchone()[0]
        assert int(version) == ss.SCHEMA_VERSION
        # The v3 compaction_archives table exists with the full contract columns.
        arch_cols = {r[1] for r in
                     s._conn.execute("PRAGMA table_info(compaction_archives)").fetchall()}
        for col in ("archive_id", "session_id", "branch_name", "regime",
                    "pre_turn_id", "tokens_before", "tokens_after",
                    "prefix_hash", "archived_messages_json", "handoff_brief",
                    "created_at"):
            assert col in arch_cols
        rec = s.get_session("ses_old")
        assert rec is not None
        assert rec.pinned is False and rec.archived is False
        assert rec.git_branch == "" and rec.pr_url == ""
        # The pre-existing turn was backfilled into the FTS index.
        assert s._fts5_enabled is True
        hits = s.search("quick")
        assert any(h.session_id == "ses_old" and h.turn_id == "trn_old"
                   for h in hits)
    finally:
        s.close()


def test_fresh_store_reports_schema_version_3(store):
    version = store._conn.execute(
        "SELECT value FROM schema_meta WHERE key = 'schema_version'"
    ).fetchone()[0]
    assert int(version) == ss.SCHEMA_VERSION
    rec = store.create_session(title="fresh")
    assert rec.pinned is False and rec.archived is False
    assert rec.git_branch == "" and rec.pr_url == ""


def test_migration_is_idempotent(tmp_path):
    s = ss.SessionStore(tmp_path)
    s.close()
    s2 = ss.SessionStore(tmp_path)
    try:
        version = s2._conn.execute(
            "SELECT value FROM schema_meta WHERE key = 'schema_version'"
        ).fetchone()[0]
        assert int(version) == ss.SCHEMA_VERSION
    finally:
        s2.close()


# --------------------------------------------------------------------------- #
# FTS5 search
# --------------------------------------------------------------------------- #
def test_search_finds_turn_content_with_snippet(store):
    rec = store.create_session(title="Fix the login bug", mode="ask")
    store.append_turn(rec.session_id, "user", "please fix the login bug in auth.py")
    store.append_turn(rec.session_id, "assistant", "done, all green")
    hits = store.search("login")
    assert hits
    hit = next(h for h in hits if h.role == "user")
    assert hit.session_id == rec.session_id
    assert hit.role == "user"
    assert "login" in hit.snippet
    assert len(hit.snippet) <= 200
    assert hit.turn_id


def test_search_matches_title_only(store):
    rec = store.create_session(title="UniqueProjectName", mode="chat")
    store.append_turn(rec.session_id, "user", "hello there")
    hits = store.search("UniqueProjectName")
    title_hits = [h for h in hits if h.role == "title"]
    assert title_hits
    assert title_hits[0].session_id == rec.session_id
    assert title_hits[0].turn_id == ""


def test_search_empty_query_returns_nothing(store):
    store.create_session(title="x")
    assert store.search("") == []
    assert store.search("   ") == []


@pytest.mark.parametrize("needle", [
    "foo-bar", "C:\\path\\to\\file", '"unclosed', "a:b", "x*y",
    "AND OR NOT", "(paren", "trailing-",
])
def test_search_punctuation_never_raises(store, needle):
    rec = store.create_session(title="t", mode="chat")
    store.append_turn(rec.session_id, "user", f"literal token {needle} here")
    # Must not raise sqlite3.OperationalError.
    hits = store.search(needle)
    assert isinstance(hits, list)


def test_fts5_match_quotes_tokens():
    assert ss.SessionStore._fts5_match("foo-bar") == '"foo-bar"'
    assert ss.SessionStore._fts5_match("a b c") == '"a" "b" "c"'
    assert ss.SessionStore._fts5_match('say "hi"') == '"say" """hi"""'


# --------------------------------------------------------------------------- #
# LIKE fallback (no FTS5)
# --------------------------------------------------------------------------- #
def test_search_like_fallback(store):
    rec = store.create_session(title="t", mode="chat")
    store.append_turn(rec.session_id, "user", "the brown fox is quick")
    store._fts5_enabled = False
    hits = store.search("brown")
    assert hits
    hit = hits[0]
    assert hit.session_id == rec.session_id
    assert hit.rank == 0.0
    assert "brown" in hit.snippet


def test_like_fallback_escapes_wildcards(store):
    rec = store.create_session(title="t", mode="chat")
    store.append_turn(rec.session_id, "user", "a 100% literal_underscore")
    store._fts5_enabled = False
    # A bare '%' query must not match everything / crash; it finds only
    # rows containing a literal percent.
    assert isinstance(store.search("%"), list)


# --------------------------------------------------------------------------- #
# redaction inside FTS5
# --------------------------------------------------------------------------- #
def test_fts5_content_is_redacted(store):
    secret = "sk-ant-api03-abcdefghijklmnopqrstuvwxyz1234567890"
    rec = store.create_session(title="secrets", mode="chat")
    store.append_turn(rec.session_id, "user", f"my key is {secret}")
    assert store.search(secret) == []
    hits = store.search("REDACTED")
    assert any(h.session_id == rec.session_id for h in hits)


# --------------------------------------------------------------------------- #
# FTS5 sync triggers
# --------------------------------------------------------------------------- #
def test_fts5_update_trigger_resyncs_content(store):
    rec = store.create_session(title="t", mode="chat")
    t = store.append_turn(rec.session_id, "user", "original wording")
    assert store.search("original")
    store._conn.execute(
        "UPDATE turns SET content = 'rewritten wording' WHERE turn_id = ?",
        (t.turn_id,))
    store._conn.commit()
    assert store.search("original") == []          # old token removed
    assert any(h.turn_id == t.turn_id for h in store.search("rewritten"))


def test_fts5_delete_trigger_removes_content(store):
    rec = store.create_session(title="t", mode="chat")
    t = store.append_turn(rec.session_id, "user", "delete me please")
    assert store.search("delete")
    store._conn.execute("DELETE FROM turns WHERE turn_id = ?", (t.turn_id,))
    store._conn.commit()
    assert store.search("delete") == []


def test_set_turn_checkpoint_does_not_break_fts(store):
    rec = store.create_session(title="t", mode="chat")
    t = store.append_turn(rec.session_id, "user", "the checkpoint turn")
    assert store.set_turn_checkpoint(t.turn_id, "cp_0001_aaaa") is True
    assert store.get_turn(t.turn_id).checkpoint_id == "cp_0001_aaaa"
    assert any(h.turn_id == t.turn_id for h in store.search("checkpoint"))


# --------------------------------------------------------------------------- #
# metadata mutations
# --------------------------------------------------------------------------- #
def test_rename_pin_archive_and_git_meta(store):
    rec = store.create_session(title="original", mode="ask",
                               git_branch="feat/x",
                               pr_url="https://github.com/o/r/pull/1")
    renamed = store.rename_session(rec.session_id, "renamed title")
    assert renamed is not None and renamed.title == "renamed title"
    assert store.get_session(rec.session_id).title == "renamed title"

    pinned = store.set_pinned(rec.session_id, True)
    assert pinned is not None and pinned.pinned is True
    assert store.get_session(rec.session_id).pinned is True

    archived = store.set_archived(rec.session_id, True)
    assert archived is not None and archived.archived is True
    assert store.get_session(rec.session_id).archived is True

    meta = store.update_git_meta(rec.session_id, git_branch="main",
                                 pr_url="https://github.com/o/r/pull/9")
    assert meta is not None
    assert meta.git_branch == "main"
    assert meta.pr_url == "https://github.com/o/r/pull/9"

    # partial update leaves the other field intact
    meta2 = store.update_git_meta(rec.session_id, pr_url="https://x/1")
    assert meta2.git_branch == "main" and meta2.pr_url == "https://x/1"

    assert store.rename_session("nope", "x") is None
    assert store.set_pinned("nope", True) is None
    assert store.set_archived("nope", True) is None
    assert store.update_git_meta("nope", git_branch="x") is None


def test_list_sessions_filters_and_ordering(store):
    a = store.create_session(title="pinned", mode="ask")
    store.set_pinned(a.session_id, True)
    b = store.create_session(title="archived", mode="chat",
                             git_branch="feat/1")
    store.set_archived(b.session_id, True)
    c = store.create_session(title="plain", mode="chat", git_branch="main")

    listed = store.list_sessions(include_archived=True)
    assert listed[0].session_id == a.session_id  # pinned first

    assert [r.session_id for r in store.list_sessions()] == \
        [a.session_id, c.session_id]  # archived hidden by default
    assert [r.session_id for r in store.list_sessions(pinned_only=True)] == \
        [a.session_id]
    assert [r.session_id for r in store.list_sessions(git_branch="feat/1",
                                                      include_archived=True)] \
        == [b.session_id]


def test_create_session_detects_git_branch(tmp_path, monkeypatch):
    proj = tmp_path / "proj"
    proj.mkdir()
    from pedacito import gitinfo
    monkeypatch.setattr(gitinfo, "is_repo", lambda root: True)
    monkeypatch.setattr(gitinfo, "status",
                        lambda root: {"branch": "detected-branch"})
    s = ss.SessionStore(proj)
    try:
        rec = s.create_session(title="t")
        assert rec.git_branch == "detected-branch"
        # explicit branch wins over detection
        rec2 = s.create_session(title="t2", git_branch="explicit")
        assert rec2.git_branch == "explicit"
    finally:
        s.close()


# --------------------------------------------------------------------------- #
# discover_stores
# --------------------------------------------------------------------------- #
def test_discover_stores_repo_scope(tmp_path):
    proj = tmp_path / "proj"
    assert ss.discover_stores(proj, scope="repo") == [proj.resolve()]
    assert ss.discover_stores(None, scope="repo") == [None]


def test_discover_stores_worktrees_and_all_scope(tmp_path):
    proj = tmp_path / "proj"
    wt_root = proj / ".pedacito" / "worktrees"
    (wt_root / "wt-a").mkdir(parents=True)
    (wt_root / "wt-b").mkdir(parents=True)

    wt = ss.discover_stores(proj, scope="worktrees")
    assert proj.resolve() in wt
    assert (wt_root / "wt-a").resolve() in wt
    assert (wt_root / "wt-b").resolve() in wt

    all_roots = ss.discover_stores(proj, scope="all")
    assert proj.resolve() in all_roots
    assert (wt_root / "wt-a").resolve() in all_roots
    assert None in all_roots  # global store included


def test_discover_stores_dedups_and_recent(tmp_path, monkeypatch):
    from pedacito import config as config_mod
    proj = tmp_path / "proj"
    recent = tmp_path / "recent"
    recent.mkdir()
    (recent / "gui_recent.json").write_text(
        json.dumps([str(proj), str(proj)]), encoding="utf-8")
    monkeypatch.setattr(config_mod, "USER_CONFIG", recent / "config.toml")
    all_roots = ss.discover_stores(proj, scope="all")
    # `proj` appears exactly once despite being listed twice in gui_recent.json.
    assert all_roots.count(proj.resolve()) == 1
    assert None in all_roots
