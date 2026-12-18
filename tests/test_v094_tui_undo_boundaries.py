"""TUI restores require a settled worker and an Ask-owned write boundary."""
from __future__ import annotations

import io
import threading
from types import SimpleNamespace

import pytest

from pedacito import checkpoints, fileio, index, llm, tools
from pedacito.tui import Config, TuiSession


@pytest.fixture
def tui(tmp_path, monkeypatch):
    cfg = Config(check_for_updates=False, allow_write=False)
    cfg.backup = False
    idx = index.Index(tmp_path, [])
    agent = SimpleNamespace(index=idx, cfg=cfg, answer=lambda *a, **kw: "Finished")
    session = TuiSession(tmp_path, cfg, agent=agent, idx=idx, headless=True,
                         stdin=io.StringIO("y\n"), stdout=io.StringIO(), lang="en")
    monkeypatch.setattr(session, "_ensure_backend", lambda: (None, agent, idx))
    monkeypatch.setattr(session, "_evict_servers", lambda: None)
    monkeypatch.setattr(session, "_refresh_warmup", lambda client: None)
    try:
        yield session
    finally:
        session.close()


def _previous_run(root):
    file = root / "prior.txt"
    file.write_bytes(b"original\n")
    checkpoints.ensure_baseline(root, "baseline")
    fileio.write(file, "prior work\n")
    return checkpoints.create_checkpoint(root, "previous", root_task_id="prior")


def _head(root):
    return next(cp for cp in checkpoints.list_checkpoints(root) if cp["head"])


def test_restore_commands_wait_even_after_stop_detaches_the_worker(tui):
    prior = _previous_run(tui.root)
    tui.headless = False
    ready, release = threading.Event(), threading.Event()

    def gather(*args, **kwargs):
        ready.set()
        assert release.wait(5)
        fileio.write(tui.root / "late.txt", "last write\n")
        return "done"

    tui.agent.gather = gather
    tui.handle_line("/ask original")
    thread = tui._task_thread
    try:
        assert ready.wait(5)
        for command in ("/undo", "/undo --force", "/undo --selective",
                        f"/checkout {prior['parent_id']}", "/rewind some-turn",
                        "/campaign restore project wp"):
            tui.handle_line(command)
            kind, message = tui.transcript[-1]
            assert kind == "error" and "Stop" in message and "wait" in message
            assert checkpoints.head_id(tui.root) == prior["id"]
            assert (tui.root / "prior.txt").read_bytes() == b"prior work\n"
        tui.handle_line("/checkpoints")
        assert prior["id"] in tui.transcript[-1][1]
        tui._cancel_task()
        tui._abandon_cancelled_task(thread)
        assert not tui._task_running
        tui.handle_line("/undo --force")
        assert "wait" in tui.transcript[-1][1]
        assert checkpoints.head_id(tui.root) == prior["id"]
    finally:
        release.set()
        thread.join(5)
    assert not thread.is_alive()
    assert _head(tui.root)["mode"] == "cancelled"
    user, = tui._session_store.lineage(tui._store_sid)
    assert user.checkpoint_id == prior["id"]
    assert (tui.root / "late.txt").exists()
    tui.handle_line("/undo")
    assert not (tui.root / "late.txt").exists()
    assert checkpoints.head_id(tui.root) == prior["id"]
    assert (tui.root / "prior.txt").read_bytes() == b"prior work\n"


@pytest.mark.parametrize("action", ["write", "move"])
def test_approved_ask_owns_only_its_tools_and_links_both_turns(tui, action):
    prior = _previous_run(tui.root)
    target = tui.root / "note.txt"
    target.write_bytes(b"manual change\r\n")
    outside = tui.root / "outside.txt"
    tui.cfg._task_mutations = ["outside.txt"]  # stale, from a previous task
    tui.cfg._root_task_id = "prior"

    def gather(*args, **kwargs):
        step = {"action": action, "file": "note.txt", "content": "approved\n",
                "to": "moved.txt"}
        observation = tools.dispatch(tui.idx, tui.cfg, step)
        outside.write_bytes(b"other editor\n")
        return observation

    tui.agent.gather = gather
    tui.handle_line("/ask update the note")
    post = _head(tui.root)
    assert post["id"] != prior["id"], tui.transcript
    assert post["root_task_id"] and post["root_task_id"] != "prior"
    effects = checkpoints.list_accepted_effects(tui.root, checkpoint_id=post["id"])
    expected = {"note.txt"} if action == "write" else {"note.txt", "moved.txt"}
    assert {e["path"] for e in effects} == expected, tui.transcript
    assert all(e["root_task_id"] == post["root_task_id"] for e in effects)
    user, assistant = tui._session_store.lineage(tui._store_sid)
    assert user.checkpoint_id == post["parent_id"] != prior["id"]
    assert assistant.checkpoint_id == post["id"]
    assert any("allowed once" in row for _, row in tui.transcript)
    tui.handle_line("/undo")
    assert target.read_bytes() == b"manual change\r\n"
    assert not (tui.root / "moved.txt").exists()
    assert (tui.root / "prior.txt").read_bytes() == b"prior work\n"
    assert outside.read_bytes() == b"other editor\n"
    assert checkpoints.head_id(tui.root) == user.checkpoint_id


@pytest.mark.parametrize("deny", [False, True])
def test_ask_without_a_write_keeps_existing_undo_target(tui, deny):
    prior = _previous_run(tui.root)
    (tui.root / "manual.txt").write_bytes(b"manual\n")
    tui.stdin = io.StringIO("n\n")

    def gather(*args, **kwargs):
        if deny:
            return tools.dispatch(tui.idx, tui.cfg, {
                "action": "write", "file": "blocked.txt", "content": "blocked"})
        return "explanation"

    tui.agent.gather = gather
    tui.handle_line("/ask explain")
    assert ("assistant", "Finished") in tui.transcript
    assert not (tui.root / "blocked.txt").exists()
    assert checkpoints.head_id(tui.root) == prior["id"]
    assert len(checkpoints.list_checkpoints(tui.root)) == 2
    assert all(not turn.checkpoint_id for turn in tui._session_store.lineage(tui._store_sid))


def test_ask_partial_write_on_cancellation_remains_selectively_undoable(tui):
    prior = _previous_run(tui.root)

    def gather(*args, **kwargs):
        fileio.write(tui.root / "partial.txt", "partial\n")
        raise llm.CancelledError("Stopped")

    tui.agent.gather = gather
    tui.handle_line("/ask do it")
    post = _head(tui.root)
    assert post["mode"] == "cancelled" and post["parent_id"] == prior["id"]
    assert post["accepted_effects"]
    tui.handle_line("/undo --selective")
    assert not (tui.root / "partial.txt").exists()
    assert (tui.root / "prior.txt").read_bytes() == b"prior work\n"


def test_failed_preimage_blocks_ask_before_writing(tui, monkeypatch):
    monkeypatch.setattr(checkpoints, "ensure_pre_run_checkpoint", lambda *a, **kw: None)
    tui.agent.gather = lambda *a, **kw: fileio.write(tui.root / "unsafe.txt", "oops")
    tui.handle_line("/ask write")
    assert not (tui.root / "unsafe.txt").exists()
    assert any("recovery point" in row for kind, row in tui.transcript if kind == "error")
