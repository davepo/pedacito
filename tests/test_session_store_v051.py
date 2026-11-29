"""WP-5101: unified persistent SessionStore and branching session trees.

Covers the SQLite WAL CRUD, branching (`/fork`, `/clone`, `/tree`), lockstep
`/rewind` (including the failure rollback), `--resume` / `--continue` (the
`latest_session` + `handoff_payload` primitives), Ask handoff payloads, secret
redaction, Windows connection cleanup, and the `fork_subagents` default.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import checkpoints as checkpoints_mod  # noqa: E402
from pedacito import session_store as ss  # noqa: E402
from pedacito import subagent  # noqa: E402
from pedacito.config import Config, apply_safe_mode  # noqa: E402


@pytest.fixture
def store(tmp_path):
    s = ss.SessionStore(tmp_path)
    yield s
    s.close()


def _session(store, mode="chat", title="a session"):
    return store.create_session(title=title, mode=mode)


# --------------------------------------------------------------------------- #
# CRUD + WAL
# --------------------------------------------------------------------------- #
def test_schema_and_wal_mode(store):
    mode = store._conn.execute("PRAGMA journal_mode").fetchone()[0]
    assert mode.lower() == "wal"
    row = store._conn.execute(
        "SELECT value FROM schema_meta WHERE key = 'schema_version'").fetchone()
    assert row is not None and int(row[0]) >= 1


def test_create_and_get_session(store):
    rec = _session(store, mode="ask", title="Fix login")
    assert rec.session_id
    assert rec.mode == "ask"
    assert rec.active_branch == "main"
    got = store.get_session(rec.session_id)
    assert got is not None and got.session_id == rec.session_id
    assert got.title == "Fix login"


def test_get_session_by_unique_prefix(store):
    rec = _session(store)
    assert store.get_session(rec.session_id[:8]).session_id == rec.session_id
    assert store.get_session("does-not-exist") is None


def test_latest_and_list_sessions(store):
    a = _session(store, mode="ask", title="first")
    b = _session(store, mode="chat", title="second")
    latest = store.latest_session()
    assert latest is not None and latest.session_id == b.session_id
    assert store.latest_session(mode="ask").session_id == a.session_id
    listed = store.list_sessions(limit=10)
    assert [s.session_id for s in listed] == [b.session_id, a.session_id]
    assert [s.session_id for s in store.list_sessions(limit=10, mode="ask")] \
        == [a.session_id]


def test_append_turn_and_lineage(store):
    rec = _session(store)
    t1 = store.append_turn(rec.session_id, "user", "hello")
    t2 = store.append_turn(rec.session_id, "assistant", "hi there",
                           checkpoint_id="cp_0001_abc")
    assert t2.parent_turn_id == t1.turn_id
    assert t1.seq == 1 and t2.seq == 2
    chain = store.lineage(rec.session_id)
    assert [t.role for t in chain] == ["user", "assistant"]
    assert chain[-1].turn_id == t2.turn_id
    # head is updated on append
    assert store.get_session(rec.session_id).head_turn_id == t2.turn_id


def test_lineage_by_turn_id(store):
    rec = _session(store)
    t1 = store.append_turn(rec.session_id, "user", "a")
    t2 = store.append_turn(rec.session_id, "assistant", "b")
    store.append_turn(rec.session_id, "user", "c")
    chain = store.lineage(rec.session_id, turn_id=t2.turn_id)
    assert [t.turn_id for t in chain] == [t1.turn_id, t2.turn_id]


# --------------------------------------------------------------------------- #
# branching: /fork, /clone, /tree
# --------------------------------------------------------------------------- #
def test_fork_clone_and_tree(store):
    rec = _session(store, mode="chat")
    t1 = store.append_turn(rec.session_id, "user", "hi")
    store.append_turn(rec.session_id, "assistant", "hello")
    branch = store.fork_branch(rec.session_id, "feature",
                               from_turn_id=t1.turn_id, summary="experiment")
    assert branch.branch_name == "feature"
    assert branch.fork_turn_id == t1.turn_id
    assert branch.parent_branch == "main"
    # a turn appended to the new branch parents from the fork point
    t3 = store.append_turn(rec.session_id, "user", "new work",
                           branch_name="feature")
    assert t3.branch_name == "feature"
    assert t3.parent_turn_id == t1.turn_id
    # clone copies the head's lineage (t1 -> t3) into a fresh session id
    clone = store.clone_session(rec.session_id)
    assert clone.session_id != rec.session_id
    clone_chain = store.lineage(clone.session_id)
    assert len(clone_chain) == 2
    assert [t.role for t in clone_chain] == ["user", "user"]
    tree = store.render_tree(rec.session_id, ascii_only=True)
    assert "main" in tree and "feature" in tree and "(active)" in tree
    assert "experiment" in tree
    assert store.render_tree("no-such-id", ascii_only=True).startswith("(no session")


def test_switch_branch(store):
    rec = _session(store)
    store.fork_branch(rec.session_id, "feature")
    switched = store.switch_branch(rec.session_id, "feature")
    assert switched.branch_name == "feature"
    assert store.get_session(rec.session_id).active_branch == "feature"
    with pytest.raises(ValueError):
        store.switch_branch(rec.session_id, "missing")


def test_fork_rejects_unknown_session_and_bad_name(store):
    with pytest.raises(ValueError):
        store.fork_branch("nope", "feature")
    rec = _session(store)
    with pytest.raises(ValueError):
        store.fork_branch(rec.session_id, "   ")


# --------------------------------------------------------------------------- #
# lockstep /rewind
# --------------------------------------------------------------------------- #
def test_rewind_without_restore_updates_heads_only(store):
    rec = _session(store, mode="ask")
    t1 = store.append_turn(rec.session_id, "user", "a")
    store.append_turn(rec.session_id, "assistant", "b")
    res = store.rewind(rec.session_id, t1.turn_id, restore_files=False)
    assert res.ok and res.files_restored == 0
    assert store.get_session(rec.session_id).head_turn_id == t1.turn_id


def test_rewind_failure_rolls_back_db(tmp_path, monkeypatch):
    proj = tmp_path / "proj"
    proj.mkdir()
    store = ss.SessionStore(proj)
    try:
        rec = _session(store, mode="ask")
        store.append_turn(rec.session_id, "user", "a")
        t2 = store.append_turn(rec.session_id, "assistant", "b",
                               checkpoint_id="cp_missing")
        t3 = store.append_turn(rec.session_id, "user", "c")

        def _boom(*a, **k):
            raise checkpoints_mod.CheckpointError("boom")

        monkeypatch.setattr(checkpoints_mod, "restore_checkpoint", _boom)
        res = store.rewind(rec.session_id, t2.turn_id, restore_files=True)
        assert res.ok is False
        assert "boom" in res.detail
        # the DB head is untouched: transcript and filesystem never diverge
        assert store.get_session(rec.session_id).head_turn_id == t3.turn_id
    finally:
        store.close()


def test_rewind_lockstep_restores_files(tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "app.py").write_text("v1\n", encoding="utf-8")
    cp = checkpoints_mod.create_checkpoint(proj, "baseline", mode="task")
    store = ss.SessionStore(proj)
    try:
        rec = _session(store, mode="ask")
        store.append_turn(rec.session_id, "user", "hi")
        t2 = store.append_turn(rec.session_id, "assistant", "done",
                               checkpoint_id=cp["id"])
        (proj / "app.py").write_text("v2\n", encoding="utf-8")
        res = store.rewind(rec.session_id, t2.turn_id, restore_files=True)
        assert res.ok
        assert res.files_restored >= 1
        assert (proj / "app.py").read_text(encoding="utf-8") == "v1\n"
        assert store.get_session(rec.session_id).head_turn_id == t2.turn_id
    finally:
        store.close()


# --------------------------------------------------------------------------- #
# handoff / export / search
# --------------------------------------------------------------------------- #
def test_handoff_payload(store):
    rec = _session(store, mode="ask", title="Fix login")
    store.append_turn(rec.session_id, "user", "please fix login")
    store.append_turn(rec.session_id, "assistant", "done")
    payload = store.handoff_payload(rec.session_id, target_mode="task")
    assert payload["ok"] is True
    assert payload["target_mode"] == "task"
    assert "please fix login" in payload["prompt"]
    assert [t["role"] for t in payload["turns"]] == ["user", "assistant"]
    # truncation bound
    small = store.handoff_payload(rec.session_id, target_mode="auto",
                                  max_chars=10)
    assert len(small["prompt"]) <= 10
    assert store.handoff_payload("nope")["ok"] is False


def test_export_jsonl_and_search(store):
    rec = _session(store, mode="ask")
    store.append_turn(rec.session_id, "user", "fix the login bug")
    out = store.export_jsonl(rec.session_id)
    assert out.exists()
    lines = [ln for ln in out.read_text(encoding="utf-8").splitlines() if ln]
    assert len(lines) == 1
    assert json.loads(lines[0])["role"] == "user"
    hits = store.search_turns("login")
    assert len(hits) == 1 and hits[0].session_id == rec.session_id
    assert store.search_turns("") == []


# --------------------------------------------------------------------------- #
# redaction
# --------------------------------------------------------------------------- #
def test_turns_are_redacted(store):
    rec = _session(store)
    secret = "sk-ant-api03-abcdefghijklmnopqrstuvwxyz1234567890"
    t = store.append_turn(rec.session_id, "user", f"my key is {secret}")
    assert secret not in t.content
    assert "REDACTED" in t.content


# --------------------------------------------------------------------------- #
# Windows connection cleanup
# --------------------------------------------------------------------------- #
def test_connection_close_releases_db_files(tmp_path):
    s = ss.SessionStore(tmp_path)
    db = s._db_path
    assert db.exists()
    s.close()
    for p in (db, Path(str(db) + "-wal"), Path(str(db) + "-shm")):
        if p.exists():
            p.unlink()


def test_context_manager_closes(tmp_path):
    with ss.SessionStore(tmp_path) as s:
        assert s._closed is False
    assert s._closed is True


# --------------------------------------------------------------------------- #
# config + fork_subagents
# --------------------------------------------------------------------------- #
def test_fork_subagents_default_and_safe_mode():
    cfg = Config()
    assert cfg.fork_subagents is True
    assert cfg.session_worktree_per_branch is False
    apply_safe_mode(cfg)
    assert cfg.fork_subagents is False


def test_tool_task_gated_by_fork_subagents():
    disabled = Config(fork_subagents=False, allow_subagents=False)
    msg = subagent.tool_task(None, disabled, None, "who calls retry?")
    assert "disabled" in msg
    enabled = Config()  # fork_subagents=True by default
    msg2 = subagent.tool_task(None, enabled, None, "who calls retry?")
    assert "disabled" not in msg2


# --------------------------------------------------------------------------- #
# CLI surface
# --------------------------------------------------------------------------- #
def test_cli_tree_subcommand_and_resume_id():
    from pedacito.cli import build_parser
    parser = build_parser()
    sub = next(a for a in parser._actions
               if a.__class__.__name__ == "_SubParsersAction")
    assert "tree" in sub.choices
    args = parser.parse_args(["chat", ".", "--resume", "ses_abc"])
    assert args.resume == "ses_abc"
    args2 = parser.parse_args(["chat", ".", "--resume"])
    assert args2.resume == "latest"
    args3 = parser.parse_args(["chat", "."])
    assert args3.resume is None


def test_global_store_when_root_is_none(tmp_path, monkeypatch):
    from pedacito import config as config_mod
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", tmp_path / "state")
    s = ss.SessionStore(None)
    try:
        rec = s.create_session(mode="gui")
        assert s.get_session(rec.session_id).mode == "gui"
    finally:
        s.close()
