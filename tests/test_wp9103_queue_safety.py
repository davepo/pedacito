"""WP-9103 Task 3E: atomic immutable queue enqueue and safe queue draining.

Covers every acceptance criterion of roadmap item 7 ("Queued follow-ups must
preserve user intent") without a real model server:

* enqueue ONE immutable request atomically, bound to project/thread/profile,
  carrying the complete option set (Plan-only, verification command, limits,
  creative, pins) and validated attachments (including images);
* never default a queued Auto to ``apply=True`` when Plan-only was requested;
* drain strictly on ``terminal_status == "success"`` -- Stop (cancelled),
  failed Auto (failed/W089), blocked and partial runs never auto-fire, even
  after a reconnect;
* pause on context drift (different project/thread/profile) and on a pending
  diff review, retaining the item visibly;
* invalid images surface a clear recoverable error, never disappear silently;
* new / unknown modes are refused visibly, never coerced to Task;
* a deterministic barrier race between enqueue and job completion produces zero
  partial or duplicate dispatch and zero writes/verification in Plan-only mode.
"""

import base64
import struct
import threading
import zlib
from types import SimpleNamespace

import pytest

from pedacito.gui import core, jobs
from pedacito.gui.routes import sessions as sessions_route


# --- helpers ------------------------------------------------------------------


def _fresh_state():
    """A State detached from disk and the global registry (no thread I/O)."""
    return core.State(session_id="wp9103-3e", load_global_threads=False)


def _job(kind="task", status="success"):
    j = core.Job(1, kind, "test")
    j.terminal_status = status
    return j


def _png_bytes(width=1, height=1):
    """A minimal, valid RGBA PNG (pure struct/zlib, no Pillow)."""
    sig = b"\x89PNG\r\n\x1a\n"
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    ihdr_chunk = b"IHDR" + ihdr
    ihdr_chunk += struct.pack(">I", zlib.crc32(ihdr_chunk))
    raw = b"\x00" + b"\xff\x00\x00\xff" * width
    idat = zlib.compress(raw)
    idat_chunk = b"IDAT" + idat
    idat_chunk += struct.pack(">I", zlib.crc32(idat_chunk))
    iend = b"IEND" + struct.pack(">I", zlib.crc32(b"IEND"))
    return (sig + struct.pack(">I", len(ihdr_chunk)) + ihdr_chunk
            + struct.pack(">I", len(idat_chunk)) + idat_chunk
            + struct.pack(">I", 0) + iend)


def _image_item(data_b64=None, name="shot.png"):
    return {"kind": "image", "name": name, "mime": "image/png",
            "data_b64": data_b64 or base64.b64encode(_png_bytes()).decode()}


def _ctx(st):
    return jobs.queue_context_fingerprint(st)


def _item(st, text="do a thing", mode="auto", *, options=None, attachments=None,
          creative=False, pinned=None, profile=""):
    return {
        "id": "q_test",
        "text": text,
        "mode": mode,
        "created_at": 0.0,
        "pinned": pinned or [],
        "attachments": attachments or [],
        "creative": creative,
        "options": options or {},
        "profile": profile,
        "context": _ctx(st),
    }


def _silent_state(st):
    """Keep a State from touching disk during a test (record add_message)."""
    recorded = []
    st.add_message = lambda *a, **kw: recorded.append((a, kw)) or {"id": 1}
    return recorded


# --- 1. atomic immutable enqueue with complete options ------------------------


def test_enqueue_auto_plan_only_preserves_complete_options_and_image(tmp_path):
    st = _fresh_state()
    st.root = tmp_path
    st.profile_request = "local"
    body = {
        "text": "add CSV export",
        "mode": "auto",
        "pinned": ["@spec.md"],
        "creative": True,
        "profile": "local",
        "options": {"plan_only": True, "verify": "python -m pytest -q",
                    "repair": 1, "max_tasks": 3, "max_minutes": 15,
                    "keep_going": False, "diagnostics": True},
        "attachments": [_image_item()],
    }
    view = sessions_route._enqueue_immutable(
        st, "wp9103-3e", body["text"], "auto", body)

    assert len(st.prompt_queue) == 1
    raw = st.prompt_queue[0]
    # complete options survived atomically, canonicalised plan-only -> no apply
    assert raw["mode"] == "auto"
    assert raw["options"]["plan_only"] is True
    assert raw["options"]["apply"] is False
    assert raw["options"]["verify"] == "python -m pytest -q"
    assert raw["options"]["max_tasks"] == 3
    assert raw["options"]["max_minutes"] == 15
    assert raw["options"]["repair"] == 1
    assert raw["pinned"] == ["@spec.md"]
    assert raw["creative"] is True
    assert raw["profile"] == "local"
    # bound to project/thread/profile at enqueue
    assert raw["context"]["root"] == str(tmp_path)
    assert raw["context"]["session_id"] == "wp9103-3e"
    assert raw["context"]["profile"] == "local"
    # the image is retained raw (data_b64) for dispatch ...
    assert any(a.get("kind") == "image" and a.get("data_b64")
               for a in raw["attachments"])
    # ... but the redacted view never leaks base64 back out
    assert all("data_b64" not in a for a in view["attachments"])
    assert view["attachments"][0]["kind"] == "image"


def test_invalid_image_enqueue_returns_recoverable_error(monkeypatch, tmp_path):
    st = _fresh_state()
    st.root = tmp_path
    # `_sessions_queue_post` reads REGISTRY from the server namespace after
    # bind_routes, so patch the registry instance itself.
    monkeypatch.setattr(core.REGISTRY, "get", lambda sid, create=False: st)
    bad = {"kind": "image", "name": "x.png", "mime": "image/png",
           "data_b64": base64.b64encode(b"this is not a png").decode()}
    code, payload = sessions_route._sessions_queue_post(
        "wp9103-3e", {"action": "enqueue", "text": "look", "mode": "task",
                      "attachments": [bad]})
    assert code == 400
    assert "Image" in payload["detail"]
    assert st.prompt_queue == []       # rejected item is never enqueued


# --- 2. drain strictly on terminal_status == "success" ------------------------


def test_drain_gates_strictly_on_terminal_status(monkeypatch):
    dispatched = []
    monkeypatch.setattr(jobs, "_dispatch_queued_prompt",
                        lambda ts, nxt: dispatched.append(nxt))
    for bad_status in ("", "cancelled", "failed", "blocked", "partial"):
        st = _fresh_state()
        job = _job("auto", bad_status)
        st.job = job
        st.prompt_queue = [_item(st)]
        jobs._drain_queue(st, job)
        assert dispatched == [], bad_status
        assert len(st.prompt_queue) == 1, bad_status   # retained, never fired

    st = _fresh_state()
    job = _job("task", "success")
    st.job = job
    st.prompt_queue = [_item(st, "next")]
    jobs._drain_queue(st, job)
    assert len(dispatched) == 1
    assert st.prompt_queue == []


def test_stop_reconnect_never_autofires(monkeypatch):
    """A cancelled job (Stop), even re-drained after reconnect, never fires."""
    dispatched = []
    monkeypatch.setattr(jobs, "_dispatch_queued_prompt",
                        lambda ts, nxt: dispatched.append(nxt))
    st = _fresh_state()
    job = _job("auto", "cancelled")
    job.cancel_event = threading.Event()
    job.cancel_event.set()
    st.job = job
    st.prompt_queue = [_item(st)]
    jobs._drain_queue(st, job)
    assert dispatched == []
    assert len(st.prompt_queue) == 1


# --- 3. never default queued Auto to apply when Plan-only was requested -------


def test_never_default_auto_to_apply_when_plan_only(monkeypatch):
    st = _fresh_state()
    captured = {}

    def fake_run_auto(job, opts):
        captured["opts"] = dict(opts)

    monkeypatch.setattr(jobs, "run_auto", fake_run_auto)

    def fake_spawn(kind, title, fn, **kw):
        captured["kind"] = kind
        captured["fn"] = fn
        return SimpleNamespace(id=1, kind=kind)

    monkeypatch.setattr(jobs, "spawn", fake_spawn)

    item = _item(st, "ship it", "auto", options={
        "plan_only": True, "verify": "python -m pytest -q",
        "max_tasks": 2, "max_minutes": 5})
    result = jobs._dispatch_queued_prompt(st, item)
    assert result is not None
    captured["fn"](None)          # invoke the run closure to capture opts
    opts = captured["opts"]
    assert opts["plan_only"] is True
    assert opts["apply"] is False           # zero writes in Plan-only mode
    assert opts["verify"] == "python -m pytest -q"
    assert opts["max_tasks"] == 2
    assert opts["max_minutes"] == 5


# --- 4. context drift and pending review pause draining -----------------------


def test_drift_changes_pause_and_retain(monkeypatch, tmp_path):
    monkeypatch.setattr(jobs, "spawn",
                        lambda *a, **kw: (_ for _ in ()).throw(
                            AssertionError("must not dispatch")))
    st = _fresh_state()
    st.root = tmp_path
    recorded = _silent_state(st)

    item = _item(st, "q", "auto")

    # different project
    st.root = tmp_path / "other"
    assert jobs._dispatch_queued_prompt(st, item) is None
    assert st.prompt_queue and st.prompt_queue[0] is item
    st.root = tmp_path

    # different thread
    st.thread_id = "some-other-thread"
    assert jobs._dispatch_queued_prompt(st, item) is None
    st.thread_id = _ctx(st)["thread_id"]

    # different active profile
    st.profile_request = "hosted"
    assert jobs._dispatch_queued_prompt(st, item) is None
    st.profile_request = ""

    # the pause notice is visible
    assert any("paused" in str(a[0][1]) for a in recorded)


def test_pending_review_pauses_draining(monkeypatch, tmp_path):
    st = _fresh_state()
    st.root = tmp_path
    _silent_state(st)
    st.review = SimpleNamespace(outcome="")     # open, unsigned diff review
    item = _item(st, "q", "task")

    monkeypatch.setattr(jobs, "spawn",
                        lambda *a, **kw: (_ for _ in ()).throw(
                            AssertionError("must not dispatch")))
    assert jobs._dispatch_queued_prompt(st, item) is None
    assert st.prompt_queue and st.prompt_queue[0] is item

    # once the review is signed off, the item dispatches
    st.review.outcome = "applied"
    st.prompt_queue = []
    monkeypatch.setattr(jobs, "spawn",
                        lambda *a, **kw: SimpleNamespace(id=1))
    assert jobs._dispatch_queued_prompt(st, item) is not None


# --- 5. invalid images never disappear silently -------------------------------


def test_invalid_image_dispatch_surfaces_error(monkeypatch, tmp_path):
    monkeypatch.setattr(jobs, "spawn",
                        lambda *a, **kw: (_ for _ in ()).throw(
                            AssertionError("must not dispatch")))
    st = _fresh_state()
    st.root = tmp_path
    recorded = _silent_state(st)
    bad = {"kind": "image", "name": "x.png", "mime": "image/png",
           "data_b64": base64.b64encode(b"junk").decode()}
    item = _item(st, "look", "task", attachments=[bad])
    assert jobs._dispatch_queued_prompt(st, item) is None
    # item consumed, but a clear error is shown (never silently dropped)
    assert st.prompt_queue == []
    assert any("could not run" in str(a[0][1]) for a in recorded)


# --- 6. new / unknown modes are refused, never coerced to Task ----------------


def test_new_mode_refused_not_coerced_to_task(monkeypatch, tmp_path):
    # `new` is a workspace switch, not a follow-up: it is refused, never mapped
    # to Task.
    assert sessions_route._normalize_queue_mode("explain") == "ask"
    with pytest.raises(ValueError):
        sessions_route._normalize_queue_mode("new")

    monkeypatch.setattr(jobs, "spawn",
                        lambda *a, **kw: (_ for _ in ()).throw(
                            AssertionError("must not dispatch")))
    st = _fresh_state()
    st.root = tmp_path
    recorded = _silent_state(st)
    item = _item(st, "a todo app", "new", options={"project": "/tmp/x"})
    assert jobs._dispatch_queued_prompt(st, item) is None
    assert any("unsupported queued mode" in str(a[0][1]) for a in recorded)


def test_unknown_mode_refused_never_coerced(monkeypatch, tmp_path):
    with pytest.raises(ValueError):
        sessions_route._normalize_queue_mode("bogus")

    monkeypatch.setattr(jobs, "spawn",
                        lambda *a, **kw: (_ for _ in ()).throw(
                            AssertionError("must not dispatch")))
    st = _fresh_state()
    st.root = tmp_path
    recorded = _silent_state(st)
    item = _item(st, "q", "bogus")
    assert jobs._dispatch_queued_prompt(st, item) is None
    assert any("unsupported queued mode" in str(a[0][1]) for a in recorded)


# --- 7. deterministic race: enqueue vs. job completion ------------------------


def test_race_enqueue_against_completion_no_partial_or_duplicate(
        monkeypatch, tmp_path):
    st = _fresh_state()
    st.root = tmp_path
    _silent_state(st)
    job = _job("task", "success")
    st.job = job

    entered = threading.Event()
    barrier = threading.Barrier(2)
    dispatched = []

    def fake_spawn(kind, title, fn, **kw):
        dispatched.append((kind, title, fn))
        entered.set()
        barrier.wait(timeout=5)
        return SimpleNamespace(id=1, kind=kind)

    monkeypatch.setattr(jobs, "spawn", fake_spawn)

    # Seed one complete queued item; the finishing worker will drain it.
    first = _item(st, "first", "task", options={"write": "review"})
    st.prompt_queue = [dict(first)]

    def finish():
        jobs._drain_queue(st, job)

    t = threading.Thread(target=finish, daemon=True)
    t.start()
    assert entered.wait(timeout=5)          # drain popped the item, inside spawn

    # The user enqueues a NEW prompt at the exact moment the worker completes.
    second = _item(st, "second", "auto",
                   options={"plan_only": True, "apply": False})
    st.prompt_queue.append(dict(second))

    barrier.wait(timeout=5)                 # let the finishing worker finish
    t.join(timeout=5)

    # Exactly one dispatch (the first item), never the just-enqueued one.
    assert len(dispatched) == 1
    assert dispatched[0][0] == "task"
    # The second item is fully retained and complete -- no partial dispatch.
    assert len(st.prompt_queue) == 1
    assert st.prompt_queue[0]["text"] == "second"
    assert st.prompt_queue[0]["options"]["plan_only"] is True
    assert st.prompt_queue[0]["options"]["apply"] is False
    assert st.prompt_queue[0]["mode"] == "auto"
