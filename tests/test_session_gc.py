"""WP-5405: `SessionStore.gc()` and `pdc sessions gc`.

Covers dry-run vs apply, auto-archiving only unpinned stale sessions, pruning
bulky old `tool` turns while preserving `summary`/`user`/`assistant` turns,
safely pruning aged `.pedacito/scratch/*.log` files, and the CLI JSON report.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import cli  # noqa: E402
from pedacito import session_store as ss  # noqa: E402

DAY = 86400.0


def _make_old_session(store, *, days: int = 40, pinned: bool = False,
                      title: str = "stale"):
    rec = store.create_session(title=title, mode="chat")
    if pinned:
        store.set_pinned(rec.session_id, True)
    old = time.time() - days * DAY
    with store._conn:
        store._conn.execute(
            "UPDATE sessions SET updated_at = ? WHERE session_id = ?",
            (old, rec.session_id))
    return rec


def _make_turn(store, sid: str, role: str, content: str, *, days: int = 20):
    turn = store.append_turn(sid, role, content)
    old = time.time() - days * DAY
    with store._conn:
        store._conn.execute(
            "UPDATE turns SET created_at = ? WHERE turn_id = ?",
            (old, turn.turn_id))
    return turn


def _make_scratch_log(proj: Path, name: str, *, days: int = 10,
                      text: str = "log line\n") -> Path:
    scratch = proj / ".pedacito" / "scratch"
    scratch.mkdir(parents=True, exist_ok=True)
    path = scratch / name
    path.write_text(text, encoding="utf-8")
    old = time.time() - days * DAY
    os.utime(path, (old, old))
    return path


def _content(store, turn_id: str) -> str:
    row = store._conn.execute(
        "SELECT content FROM turns WHERE turn_id = ?", (turn_id,)).fetchone()
    return str(row["content"])


def _seed_gc(proj: Path):
    store = ss.SessionStore(proj)
    stale = _make_old_session(store, title="old unpinned")
    pinned = _make_old_session(store, title="old pinned", pinned=True)
    fresh = store.create_session(title="fresh", mode="chat")

    tool = _make_turn(store, stale.session_id, "tool",
                      "UNIQUETOOLTOKEN " + ("z" * 2000))
    summary = _make_turn(store, stale.session_id, "summary", "s" * 900)
    user = _make_turn(store, stale.session_id, "user", "u" * 900)
    assistant = _make_turn(store, stale.session_id, "assistant", "a" * 900)

    recent_tool = _make_turn(store, fresh.session_id, "tool",
                             "RECENTTOOL " + ("r" * 2000), days=0)
    # Appending turns bumps `sessions.updated_at`; re-age the stale row after
    # seeding so the archive rule sees it as genuinely stale.
    old = time.time() - 40 * DAY
    with store._conn:
        store._conn.execute(
            "UPDATE sessions SET updated_at = ? WHERE session_id = ?",
            (old, stale.session_id))
    stale_log = _make_scratch_log(proj, "stale.log", days=10)
    fresh_log = _make_scratch_log(proj, "fresh.log", days=0)
    return {
        "store": store, "stale": stale, "pinned": pinned, "fresh": fresh,
        "tool": tool, "summary": summary, "user": user,
        "assistant": assistant, "recent_tool": recent_tool,
        "stale_log": stale_log, "fresh_log": fresh_log,
    }


def test_gc_dry_run_reports_without_mutating(tmp_path):
    seeded = _seed_gc(tmp_path)
    store = seeded["store"]
    try:
        tool_before = _content(store, seeded["tool"].turn_id)
        report = store.gc(dry_run=True)
        assert report.dry_run is True
        assert report.sessions_archived == 1
        assert report.archived_session_ids == (seeded["stale"].session_id,)
        assert report.tool_turns_pruned == 1
        assert report.tool_bytes_freed > 0
        assert report.preserved_summaries == 1
        assert report.scratch_files_removed == 1
        assert report.scratch_bytes_freed > 0
        # Nothing changed.
        assert store.get_session(seeded["stale"].session_id).archived is False
        assert _content(store, seeded["tool"].turn_id) == tool_before
        assert seeded["stale_log"].exists()
    finally:
        store.close()


def test_gc_applies_archive_prune_and_preserves_summaries(tmp_path):
    seeded = _seed_gc(tmp_path)
    store = seeded["store"]
    try:
        report = store.gc()
        assert report.dry_run is False
        assert report.sessions_archived == 1
        assert report.archived_session_ids == (seeded["stale"].session_id,)
        assert store.get_session(seeded["stale"].session_id).archived is True
        # Pinned and fresh sessions are untouched.
        assert store.get_session(seeded["pinned"].session_id).archived is False
        assert store.get_session(seeded["fresh"].session_id).archived is False

        assert report.tool_turns_pruned == 1
        pruned = _content(store, seeded["tool"].turn_id)
        assert pruned.startswith("[pruned tool output: ")
        assert "chars removed by sessions gc]" in pruned
        assert "UNIQUETOOLTOKEN" not in pruned
        # FTS5 follows the UPDATE trigger, so the old token no longer matches.
        assert store.search("UNIQUETOOLTOKEN") == []

        # Summary/user/assistant turns are never modified.
        assert _content(store, seeded["summary"].turn_id) == "s" * 900
        assert _content(store, seeded["user"].turn_id) == "u" * 900
        assert _content(store, seeded["assistant"].turn_id) == "a" * 900
        assert report.preserved_summaries == 1

        assert not seeded["stale_log"].exists()
        assert seeded["fresh_log"].exists()
        assert _content(store, seeded["recent_tool"].turn_id).startswith(
            "RECENTTOOL")
    finally:
        store.close()


def test_gc_pinned_session_is_never_archived(tmp_path):
    with ss.SessionStore(tmp_path) as store:
        only = _make_old_session(store, pinned=True)
        report = store.gc()
        assert report.sessions_archived == 0
        assert report.archived_session_ids == ()
        assert store.get_session(only.session_id).archived is False


def test_gc_zero_days_disables_every_rule(tmp_path):
    seeded = _seed_gc(tmp_path)
    store = seeded["store"]
    try:
        report = store.gc(auto_archive_days=0, tool_output_gc_days=0,
                          scratch_max_age_days=0)
        assert report.sessions_archived == 0
        assert report.tool_turns_pruned == 0
        assert report.scratch_files_removed == 0
        assert store.get_session(seeded["stale"].session_id).archived is False
        assert "UNIQUETOOLTOKEN" in _content(store, seeded["tool"].turn_id)
        assert seeded["stale_log"].exists()
    finally:
        store.close()


def test_gc_small_tool_output_under_threshold_is_kept(tmp_path):
    with ss.SessionStore(tmp_path) as store:
        rec = _make_old_session(store)
        turn = _make_turn(store, rec.session_id, "tool", "tiny output")
        report = store.gc(tool_output_max_chars=400)
        assert report.tool_turns_pruned == 0
        assert _content(store, turn.turn_id) == "tiny output"


def test_gc_scratch_skips_symlink_to_outside_file(tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    outside = tmp_path / "outside-secret.log"
    outside.write_text("must survive\n", encoding="utf-8")
    scratch = proj / ".pedacito" / "scratch"
    scratch.mkdir(parents=True)
    link = scratch / "escape.log"
    try:
        link.symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available on this platform")
    old = time.time() - 10 * DAY
    os.utime(outside, (old, old))
    with ss.SessionStore(proj) as store:
        report = store.gc()
    assert report.scratch_files_removed == 0
    assert outside.exists()
    assert link.exists()


def test_cli_sessions_gc_dry_run_json(tmp_path, capsys):
    proj = tmp_path / "proj"
    proj.mkdir()
    seeded = _seed_gc(proj)
    seeded["store"].close()
    code = cli.main(["sessions", "gc", "--dry-run", "--json",
                     "--project", str(proj)])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["dry_run"] is True
    assert payload["sessions_archived"] == 1
    assert payload["tool_turns_pruned"] == 1
    assert payload["scratch_files_removed"] == 1
    assert payload["archived_session_ids"] == [seeded["stale"].session_id]
    # Dry run left everything in place.
    with ss.SessionStore(proj) as store:
        assert store.get_session(seeded["stale"].session_id).archived is False
        assert "UNIQUETOOLTOKEN" in _content(store, seeded["tool"].turn_id)
    assert seeded["stale_log"].exists()
