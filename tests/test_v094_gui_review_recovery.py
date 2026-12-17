"""WP00-U: ownership starts at human acceptance, including after a restart."""
# ruff: noqa: F811

import errno
import hashlib
import json
import shutil
import subprocess

import pytest
from test_gui import gui  # noqa: F401

from pedacito import checkpoints, edits, fileio, review, session_store
from pedacito.config import Config
from pedacito.gui import core, jobs, server
from pedacito.loop.phases import execute_step
from pedacito.loop.types import task_context


@pytest.fixture
def state(tmp_path, monkeypatch):
    st = core.State(load_global_threads=False)
    monkeypatch.setitem(core.REGISTRY._states, st.session_id, st)
    st.set_root(tmp_path)
    st.cfg = Config(model="offline")
    return st


def _result(rel, old, new, **kwargs):
    return edits.Result(True, rel, "proposed", before=old, after=new,
                        sha=hashlib.sha256(old.encode()).hexdigest(), **kwargs)


def _stage(st, *results, writer=None):
    diffs = review.diffs_from_results(results, st.root)
    return st.stage_review({
        "task": "fix text", "diffs": diffs,
        "writer": writer or (lambda: review.write_files(st.root, diffs, None)),
    })


def _metadata(st):
    with session_store.SessionStore(st.root, read_only=True) as store:
        return store.get_session(st.active_thread_store_id).metadata


def test_loop_queue_hand_edit_partial_accept_and_selective_undo(state, monkeypatch):
    root = state.root
    gap = "".join(f"line {i}\n" for i in range(25))
    old = "first\n" + gap + "last\n"
    path = root / "main.txt"
    raw = b"\xef\xbb\xbf" + old.replace("\n", "\r\n").encode()
    path.write_bytes(raw)
    other = root / "other.txt"
    other.write_bytes(b"outside\n")
    checkpoints.acquire_pre_run_checkpoint(root, root_task_id="task-14")
    publish = state.bus.publish

    def on_event(kind, **payload):
        if kind == "review":
            rv = state.review
            key = {"session_id": state.session_id, "review_id": rv.review_id}
            other.write_bytes(b"edited outside review\n")
            status, data = server._rediff({}, {
                **key, "rel": "main.txt", "text": "hand\n" + gap + "also hand\n"})
            assert status == 200 and len(data["hunks"]) == 2
            status, data = server._decide({}, {
                **key, "action": "apply", "files": ["main.txt"],
                "accepted_hunks": {"main.txt": [0]}})
            assert status == 200, data
        return publish(kind, **payload)

    monkeypatch.setattr(state.bus, "publish", on_event)
    monkeypatch.setattr(review, "RUNNER", None)
    core.install_runner()
    results = execute_step._review(root, [
        _result("main.txt", old, "model proposal\n"),
        _result("other.txt", "outside\n", "excluded\n"),
    ], "update", state.cfg, None, "review")
    assert results[0].message == "applied via review"
    assert "not written" in results[1].message
    assert path.read_bytes() == raw.replace(b"first", b"hand")
    effect, = checkpoints.list_accepted_effects(root)
    assert effect["path"] == "main.txt" and effect["checkpoint_id"]
    assert effect["root_task_id"] == "task-14"
    assert effect["acceptance_type"] == "review"
    assert effect["metadata"]["review_id"] == state.review.review_id
    assert effect["metadata"]["accepted_hunks"] == [0]
    assert effect["metadata"]["edited"]
    assert effect["before_sha"] == hashlib.sha256(raw).hexdigest()
    assert effect["after_sha"] == hashlib.sha256(path.read_bytes()).hexdigest()
    result = checkpoints.undo_last_run(root, selective=True)
    assert result["ok"], result
    assert path.read_bytes() == raw
    assert other.read_bytes() == b"edited outside review\n"


def test_shutdown_open_project_and_session_do_not_decide(state, monkeypatch):
    root = state.root
    path = root / "a.txt"
    path.write_bytes(b"original\n")
    job = state.begin_job("task", "update")
    state.add_message("user", "update")
    diffs = review.diffs_from_results([_result("a.txt", "original\n", "proposed\n")])
    monkeypatch.setattr(review, "RUNNER", None)
    core.install_runner()
    state.bus.close()
    outcome, _ = review.run("", "nonce", lambda: pytest.fail("auto-applied"),
                            diffs=diffs, task="update")
    assert outcome == "pending"
    rv = state.review
    assert state.review_rediff(rv.id, "a.txt", "private draft\n")
    job.terminal_status = "success"
    state.end_job(job)
    assert not state.last_job_done and job.terminal_status == "waiting_review"
    sid, tid = state.active_thread_store_id, state.thread_id
    meta = _metadata(state)
    assert meta["last_status"] == "waiting_review"
    assert meta["review_ref"] == rv.review_id
    thread = (core.threads_dir(root) / f"{tid}.json").read_text(encoding="utf-8")
    assert json.loads(thread)["review_ref"] == rv.review_id
    assert "private draft" not in thread

    fresh = core.State(load_global_threads=False)
    monkeypatch.setitem(core.REGISTRY._states, state.session_id, fresh)
    monkeypatch.setattr(jobs.cli_mod, "_config", lambda args: Config(model="offline"))
    monkeypatch.setattr(jobs.cli_mod, "_root", lambda args: root)
    monkeypatch.setattr(jobs, "_probe_server", lambda *a: None)
    opening = fresh.begin_job("open", "open")
    jobs.open_project(str(root), "", job=opening)
    fresh.end_job(opening)
    assert fresh.attention_state() == "waiting_review"
    assert _metadata(fresh)["last_status"] == "waiting_review"
    assert fresh.review_meta_brief()["pending"]
    assert fresh.review_file(rv.id, "a.txt")["after"] == "private draft\n"
    fresh.new_thread()
    assert fresh.review is None and not fresh.review_queue.pending_reviews()
    assert not fresh.decide_review(rv.id, "apply", None)[0]
    status, result = server._sessions_open(sid, {})
    assert status == 200 and result["status"] == "waiting_review", result
    assert result["review"]["review_id"] == rv.review_id and fresh.thread_id == tid
    assert path.read_bytes() == b"original\n" and not checkpoints.list_accepted_effects(root)
    assert fresh.decide_review(rv.id, "apply", None)[0]
    assert path.read_bytes() == b"private draft\n"
    effect, = checkpoints.list_accepted_effects(root)
    assert effect["acceptance_id"] == rv.review_id
    assert not _metadata(fresh)["review_ref"]
    again = core.State(load_global_threads=False)
    again.set_root(root)
    assert again.review is None
    assert checkpoints.undo_last_run(root, selective=True)["ok"]
    assert path.read_bytes() == b"original\n"


@pytest.mark.parametrize("change", [b"outside\n", b"proposal\n", b"before\r\n", None])
def test_reopen_conflict_requires_explicit_reload(state, monkeypatch, change):
    root = state.root
    path = root / "a.txt"
    path.write_bytes(b"before\n")
    rv = _stage(state, _result("a.txt", "before\n", "proposal\n"),
                _result("b.txt", "", "new\n"))
    if change is None:
        path.unlink()
    else:
        path.write_bytes(change)
    fresh = core.State(load_global_threads=False)
    fresh.set_root(root)
    monkeypatch.setitem(core.REGISTRY._states, state.session_id, fresh)
    key = {"session_id": state.session_id, "review_id": rv.review_id}
    status, data = server._decide({}, {**key, "action": "apply"})
    assert status == 409 and data["conflict"] and data["recoverable"], data
    assert fresh.review_meta()["pending"] and not fresh.review.done.is_set()
    assert (path.read_bytes() if path.exists() else None) == change
    assert not (root / "b.txt").exists() and not checkpoints.list_accepted_effects(root)
    status, data = server._review_reload({}, key)
    assert status == 200 and "a.txt" in data["reloaded_files"]
    assert not (root / "b.txt").exists()
    assert server._decide({}, {"id": rv.id, "action": "apply"})[0] == 200
    assert path.read_bytes().splitlines() == [b"proposal"]
    assert (root / "b.txt").read_bytes() == b"new\n"


def test_absent_is_not_empty_and_rejection_retires_reference(state):
    rv = _stage(state, _result("new.txt", "", "new\n"),
                writer=lambda: pytest.fail("writer ran before preflight"))
    path = state.root / "new.txt"
    path.touch()
    status, data = server._decide({}, {"id": rv.id, "action": "apply"})
    assert status == 409 and data["code"] == "stale_review"
    assert server._decide({}, {"id": rv.id, "action": "reject"})[0] == 200
    fresh = core.State(load_global_threads=False)
    fresh.set_root(state.root)
    assert fresh.review is None and path.read_bytes() == b""
    assert not checkpoints.list_accepted_effects(state.root)


def test_queue_writer_gets_only_accepted_content_and_failure_is_retryable(state):
    root = state.root
    (root / "keep.txt").write_bytes(b"original\n")
    diffs = review.diffs_from_results([
        _result("keep.txt", "original\n", "proposed\n"),
        _result("skip.txt", "", "not accepted\n"),
    ])
    attempts = []

    def writer(accepted):
        attempts.append(accepted)
        if len(attempts) == 1:
            return False, "write failed"
        for rel, text in accepted.items():
            (root / rel).write_bytes(text.encode())
        return True, "written"

    rv = state.review_queue.stage(task="queue", diffs=diffs, writer=writer)
    key = {"session_id": state.session_id, "review_id": rv.review_id}
    assert server._rediff({}, {**key, "rel": "keep.txt", "text": "edited\n"})[0] == 200
    body = {**key, "accepted_hunks": {"skip.txt": []}, "action": "apply"}
    assert server._decide({}, body)[0] == 409
    assert not checkpoints.list_accepted_effects(root)
    assert len(state.review.diffs) == 2 and state.review_meta()["pending"]
    assert server._decide({}, body)[0] == 200
    assert attempts == [{"keep.txt": "edited\n"}] * 2
    effect, = checkpoints.list_accepted_effects(root)
    assert effect["path"] == "keep.txt"
    assert checkpoints.undo_last_run(root, selective=True)["ok"]
    assert (root / "keep.txt").read_bytes() == b"original\n"
    assert not (root / "skip.txt").exists()


def test_rename_and_delete_effects_exclude_unselected_rename_sources(state):
    root = state.root
    for name in ("old", "remove", "leave"):
        (root / f"{name}.txt").write_bytes(b"text\n")
    rv = _stage(state,
                _result("new.txt", "", "text\n", renames_from=("old.txt",)),
                _result("remove.txt", "text\n", "", deleted=True),
                _result("skip.txt", "", "text\n", renames_from=("leave.txt",)))
    (root / "leave.txt").write_bytes(b"changed externally\n")
    ok, detail = state.decide_review(rv.id, "apply", ["new.txt", "remove.txt"])
    assert ok, detail
    assert {e["path"]: e["operation"] for e in checkpoints.list_accepted_effects(root)} == {
        "old.txt": "delete", "new.txt": "create", "remove.txt": "delete"}
    assert checkpoints.undo_last_run(root, selective=True)["ok"]
    assert (root / "old.txt").read_bytes() == (root / "remove.txt").read_bytes() == b"text\n"
    assert (root / "leave.txt").read_bytes() == b"changed externally\n"
    assert not (root / "new.txt").exists()


def test_review_reference_cannot_move_between_sessions_threads_or_roots(state):
    root = state.root
    _stage(state, _result("new.txt", "", "new\n"))
    other = core.State("other", load_global_threads=False)
    other.set_root(root)
    assert other.review is None
    copied = root / "copy"
    shutil.copytree(core.threads_dir(root), core.threads_dir(copied))
    fresh = core.State(load_global_threads=False)
    fresh.set_root(copied)
    assert fresh.review is None
    rec = core.load_thread_records(root)[0]
    rec["id"] = "different"
    fresh.set_root(root, thread_records=[rec])
    assert fresh.review is None
    assert not (root / "new.txt").exists()


def test_three_review_runs_undo_via_gui_preserves_external_and_staged(
        gui, tmp_path, monkeypatch):
    """G1: execute_step._review checkpoints keep root_task_id across runs."""
    root = (tmp_path / "proj").resolve()
    root.mkdir()
    def git(*args):
        return subprocess.run(
            ["git", *args], cwd=str(root), check=True, capture_output=True,
            text=True, encoding="utf-8")
    git("init", "-q")
    git("config", "user.email", "a@b.c")
    git("config", "user.name", "test")
    (root / "owned.py").write_text("owned v0\n", encoding="utf-8")
    (root / "shared.py").write_text("shared v0\n", encoding="utf-8")
    (root / "unrelated.txt").write_text("unrelated v0\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-qm", "init")

    rid = "root-review-3runs"
    cfg = Config(model="offline")
    ctx = task_context(cfg)
    ctx.root_task_id = rid
    ctx.task_id = rid
    core.STATE.set_root(root)
    core.STATE.cfg = cfg
    publish = core.STATE.bus.publish

    def on_event(kind, **payload):
        if kind == "review":
            rv = core.STATE.review
            status, data = server._decide({}, {
                "session_id": core.STATE.session_id,
                "review_id": rv.review_id, "action": "apply"})
            assert status == 200, data
        return publish(kind, **payload)

    monkeypatch.setattr(core.STATE.bus, "publish", on_event)
    post_ids = []
    for n in range(1, 4):
        old = (root / "owned.py").read_text(encoding="utf-8")
        new = f"owned v{n}\n"
        checkpoints.acquire_pre_run_checkpoint(
            root, f"baseline before review run {n}", root_task_id=rid)
        results = execute_step._review(
            root, [_result("owned.py", old, new)],
            f"update run {n}", cfg, None, f"review-{n}")
        assert results[0].message == "applied via review"
        post_ids.append(checkpoints.head_id(root))
        assert (root / "owned.py").read_text(encoding="utf-8") == new
    entries = checkpoints.list_checkpoints(root)
    by_id = {c["id"]: c for c in entries}
    assert [by_id[cid]["root_task_id"] for cid in post_ids] == [rid] * 3

    (root / "shared.py").write_text("shared by B\n", encoding="utf-8")
    (root / "unrelated.txt").write_text("unrelated by B\n", encoding="utf-8")
    git("add", "unrelated.txt")
    index_before = (root / ".git" / "index").read_bytes()
    body = {"selective": True, "root": str(root), "root_task_id": rid}
    status, preview = gui.post("/api/undo", body)
    assert status == 200 and preview["ok"] is True, preview
    assert preview["dry_run"] is True
    assert preview["would_restore"] == ["owned.py"]
    assert preview["runs"] == post_ids
    assert "shared.py" in preview["preserved_external"]
    assert "unrelated.txt" in preview["preserved_external"]
    assert (root / "owned.py").read_text(encoding="utf-8") == "owned v3\n"

    status, result = gui.post("/api/undo", {**body, "apply": True})
    assert status == 200 and result["ok"] is True, result
    assert result["runs"] == post_ids
    assert result["restored"] == ["owned.py"]
    assert (root / "owned.py").read_text(encoding="utf-8") == "owned v0\n"
    assert (root / "shared.py").read_text(encoding="utf-8") == "shared by B\n"
    assert (root / "unrelated.txt").read_text(encoding="utf-8") == "unrelated by B\n"
    assert (root / ".git" / "index").read_bytes() == index_before
    assert "unrelated.txt" in git("diff", "--cached", "--name-only").stdout


def test_read_only_thread_save_warns_once_until_recovered(state, monkeypatch, capsys):
    write = fileio.write_bytes
    calls = []

    def fail(path, data):
        calls.append(path)
        raise OSError(errno.EROFS, "read-only filesystem", f"temp-{len(calls)}")

    monkeypatch.setattr(fileio, "write_bytes", fail)
    for _ in range(5):
        state.save_active_thread(force=True)
    err = capsys.readouterr().err
    assert len(calls) == 5 and err.count("could not save thread") == 1
    assert str(calls[0]) in err and "read-only filesystem" in err
    monkeypatch.setattr(fileio, "write_bytes", write)
    state.save_active_thread(force=True)
    monkeypatch.setattr(fileio, "write_bytes", fail)
    state.save_active_thread(force=True)
    assert capsys.readouterr().err.count("could not save thread") == 1
