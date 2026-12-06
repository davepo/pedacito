"""WP-8204a: SessionStore as the single source of truth for session history.

Verifies the legacy-store consolidation:
- `SessionStore` holds conversation history durably (single source of truth),
  including re-recording legacy checkpoints via `import_legacy_checkpoint`.
- `checkpoint.py` is a read-only migration adapter: `import_legacy` /
  `import_into_store` read legacy `.pedacito/checkpoints/*.json` files into a
  `SessionStore` without modifying them, while `save`/`load`/`latest`/`render`
  keep their backwards-compatible behaviour.
- `sessions.py` is a view over `SessionStore` (`store_sessions`) with one
  documented retention model (`RETENTION_MODEL`).
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import checkpoint  # noqa: E402
from pedacito import session_store as ss  # noqa: E402
from pedacito import sessions as sessions_mod  # noqa: E402
from pedacito.config import Config  # noqa: E402


# --------------------------------------------------------------------------- #
# 1. SessionStore is the single source of truth
# --------------------------------------------------------------------------- #
def test_session_store_is_single_source_of_truth(tmp_path):
    with ss.SessionStore(tmp_path) as store:
        sess = store.create_session(title="Fix login", mode="ask")
        store.append_turn(sess.session_id, "user", "please fix the login bug")
        store.append_turn(sess.session_id, "assistant", "done")
        sid = sess.session_id
    # A fresh open reads the same durable record back.
    with ss.SessionStore(tmp_path) as store:
        got = store.get_session(sid)
        assert got is not None and got.title == "Fix login"
        assert [t.role for t in store.lineage(sid)] == ["user", "assistant"]
        assert [t.content for t in store.lineage(sid)] == [
            "please fix the login bug", "done"]


def test_import_legacy_checkpoint_records_a_session(tmp_path):
    with ss.SessionStore(tmp_path) as store:
        sess = store.import_legacy_checkpoint(
            task="find the retry bug", reply="fixed it in sync.py",
            mode="chat",
            messages=[{"role": "user", "content": "find it"},
                      {"role": "assistant", "content": "read src/sync.py"}],
            metadata={"steps": ["read src/sync.py"]})
        assert sess is not None and sess.mode == "chat"
        chain = store.lineage(sess.session_id)
        assert chain[0].role == "user"
        assert chain[0].content == "find the retry bug"
        assert chain[-1].role == "assistant"
        assert chain[-1].content == "fixed it in sync.py"
        assert sess.metadata.get("steps") == ["read src/sync.py"]


# --------------------------------------------------------------------------- #
# 2. checkpoint.py: read-only migration adapter
# --------------------------------------------------------------------------- #
def test_checkpoint_import_legacy_reads_files_into_session_store(tmp_path):
    cfg = Config()
    cfg.log_sessions = True
    checkpoint.save(tmp_path, "ask", "find the retry bug", [], "fixed it", cfg)
    checkpoint.save(tmp_path, "chat", "auth refactor", [], "done", cfg)

    result = checkpoint.import_legacy(tmp_path)
    assert result["imported"] == 2
    assert len(result["session_ids"]) == 2

    with ss.SessionStore(tmp_path) as store:
        titles = {r.title for r in store.list_sessions(limit=10)}
        assert titles == {"find the retry bug", "auth refactor"}


def test_checkpoint_import_legacy_is_read_only_over_files(tmp_path):
    cfg = Config()
    cfg.log_sessions = True
    p = checkpoint.save(tmp_path, "ask", "task", [], "reply", cfg)
    assert p is not None and p.is_file()
    before = p.read_bytes()

    result = checkpoint.import_legacy(tmp_path)
    assert result["imported"] == 1
    # The legacy file is read, never rewritten or deleted.
    assert p.read_bytes() == before
    assert p.is_file()


def test_checkpoint_import_into_store_single_record(tmp_path):
    cfg = Config()
    cfg.log_sessions = True
    checkpoint.save(tmp_path, "chat", "t", [], "r", cfg)
    cp = checkpoint.latest(tmp_path, "chat")
    assert cp is not None

    with ss.SessionStore(tmp_path) as store:
        sid = checkpoint.import_into_store(store, cp)
        assert sid
        assert store.get_session(sid).title == "t"

    # Degenerate inputs never raise and record nothing.
    assert checkpoint.import_into_store(None, cp) == ""
    assert checkpoint.import_into_store(object(), cp) == ""


def test_legacy_checkpoint_secret_scrubbed_on_import(tmp_path):
    secret = "sk-abcdefghijklmnopqrstuvwxyz"
    cfg = Config()
    cfg.log_sessions = True
    cfg.redact_secrets = True
    checkpoint.save(tmp_path, "ask", f"use {secret}", [],
                    f"key {secret}", cfg)
    checkpoint.import_legacy(tmp_path)

    with ss.SessionStore(tmp_path) as store:
        rec = store.latest_session()
        blob = " ".join(t.content for t in store.lineage(rec.session_id))
        assert secret not in blob


# --------------------------------------------------------------------------- #
# 3. sessions.py: view over SessionStore + unified retention model
# --------------------------------------------------------------------------- #
def test_sessions_store_view_reflects_session_store(tmp_path):
    with ss.SessionStore(tmp_path) as store:
        store.create_session(title="Fix login", mode="ask")
        store.create_session(title="Refactor auth", mode="chat")

    rows = sessions_mod.store_sessions(tmp_path)
    assert {r["title"] for r in rows} == {"Fix login", "Refactor auth"}
    assert all(r["session_id"] for r in rows)
    assert all(r["mode"] in ("ask", "chat") for r in rows)
    # Newest first.
    assert rows[0]["updated_at"] >= rows[-1]["updated_at"]


def test_sessions_store_view_is_empty_without_a_store(tmp_path):
    assert sessions_mod.store_sessions(tmp_path) == []


def test_sessions_store_view_sees_imported_legacy_checkpoints(tmp_path):
    cfg = Config()
    cfg.log_sessions = True
    checkpoint.save(tmp_path, "ask", "imported task", [], "reply", cfg)
    checkpoint.import_legacy(tmp_path)

    rows = sessions_mod.store_sessions(tmp_path)
    assert any(r["title"] == "imported task" for r in rows)


def test_sessions_documents_one_retention_model():
    text = sessions_mod.RETENTION_MODEL
    assert "SessionStore.gc" in text
    assert "auto_archive_days" in text
    assert "checkpoint_gc" in text
    assert "single model" in text
