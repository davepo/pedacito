"""GPU lease wait-state telemetry (WP-5403a).

Covers ``ModelLeaseManager.wait_state()``, the additive ``snapshot()["waiters"]``
surface, and the ``lease_waiting`` / ``lease_acquired`` event emission on the
active ``SessionContext.event_bus``, plus the hosted-URL bypass running
concurrently with a held local lease.
"""
from __future__ import annotations

import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import leases  # noqa: E402
from pedacito import session_ctx  # noqa: E402

LOCAL = "http://127.0.0.1:1234/v1"
HOSTED = "https://api.example.com/v1"


class RecordingBus:
    """A minimal stand-in for a ``SessionEventBus`` that records events."""

    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []

    def emit(self, kind: str, **fields) -> None:
        self.events.append((kind, dict(fields)))


@pytest.fixture
def mgr():
    return leases.ModelLeaseManager()


@pytest.fixture(autouse=True)
def _reset_default():
    leases.reset_default_lease_manager()
    yield
    leases.reset_default_lease_manager()


def _clock():
    """A controllable monotonic clock for deterministic wait-seconds checks."""
    state = {"t": 0.0}

    def now():
        return state["t"]

    now.state = state
    return now


def _wait_until(cond, timeout: float = 5.0) -> bool:
    """Poll ``cond()`` until True (robust against thread-start jitter)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(0.01)
    return False


def _blocking_acquire(mgr, session_id, model, got, *, timeout_s=0.0, ctx=None):
    """Spawn a worker that blocks on ``acquire``, then marks and releases."""
    def run():
        got[session_id] = "waiting"
        try:
            if ctx is not None:
                with session_ctx.use_session(ctx):
                    handle = mgr.acquire(session_id, LOCAL, model,
                                         timeout_s=timeout_s)
            else:
                handle = mgr.acquire(session_id, LOCAL, model,
                                     timeout_s=timeout_s)
        except Exception as exc:            # noqa: BLE001
            got[session_id] = type(exc).__name__
            return
        got[session_id] = "acquired"
        handle.release()

    thread = threading.Thread(target=run)
    thread.start()
    return thread


# ---------------------------------------------------------------- wait_state
def test_wait_state_none_when_idle_or_holding(mgr):
    assert mgr.wait_state("s1") is None          # idle
    handle = mgr.acquire("s1", LOCAL, "model-a")
    try:
        assert mgr.wait_state("s1") is None      # holding, not waiting
    finally:
        handle.release()
    assert mgr.wait_state("s1") is None          # released again


def test_wait_state_reports_holder_and_position(mgr):
    clock = _clock()
    mgr._clock = clock
    held = mgr.acquire("s1", LOCAL, "model-a")
    got: dict[str, str] = {}

    thread = _blocking_acquire(mgr, "s2", "model-b", got)
    try:
        assert _wait_until(lambda: mgr.snapshot()["waiters"] != [])
        clock.state["t"] = 2.0
        info = mgr.wait_state("s2")
        assert info is not None
        assert info.waiting is True
        assert info.session_id == "s2"
        assert info.requested_model == "model-b"
        assert info.requested_server == "http://127.0.0.1:1234"
        assert info.holder_session_id == "s1"
        assert info.holder_model == "model-a"
        assert info.exclusive_holder is False
        assert info.queue_position == 1
        assert info.wait_seconds == 2.0

        d = info.to_dict()
        assert d == {
            "waiting": True,
            "session_id": "s2",
            "requested_model": "model-b",
            "requested_server": "http://127.0.0.1:1234",
            "holder_session_id": "s1",
            "holder_model": "model-a",
            "exclusive_holder": False,
            "wait_seconds": 2.0,
            "queue_position": 1,
        }
    finally:
        held.release()
        thread.join(5)
    assert got.get("s2") == "acquired"


# -------------------------------------------------------------- snapshot
def test_snapshot_waiters_lists_and_clears(mgr):
    held = mgr.acquire("s1", LOCAL, "model-a")
    got_b: dict[str, str] = {}
    got_c: dict[str, str] = {}

    tb = _blocking_acquire(mgr, "s2", "model-b", got_b)
    assert _wait_until(lambda: mgr.snapshot()["waiters"] != [])
    tc = _blocking_acquire(mgr, "s3", "model-c", got_c)
    try:
        assert _wait_until(lambda: len(mgr.snapshot()["waiters"]) == 2)
        waiters = mgr.snapshot()["waiters"]
        by_sid = {w["session_id"]: w for w in waiters}
        assert set(by_sid) == {"s2", "s3"}
        assert by_sid["s2"]["model_id"] == "model-b"
        assert by_sid["s2"]["server_url"] == "http://127.0.0.1:1234"
        assert by_sid["s2"]["holder_session_id"] == "s1"
        assert by_sid["s2"]["holder_model"] == "model-a"
        assert by_sid["s2"]["exclusive_holder"] is False
        assert by_sid["s2"]["queue_position"] == 1
        assert by_sid["s3"]["queue_position"] == 2
        assert all(w["wait_seconds"] >= 0.0 for w in waiters)
    finally:
        held.release()
        tb.join(5)
        tc.join(5)
    assert got_b.get("s2") == "acquired"
    assert got_c.get("s3") == "acquired"
    assert mgr.snapshot()["waiters"] == []


# ---------------------------------------------------------- event emission
def test_events_emitted_on_contention(mgr):
    held = mgr.acquire("s1", LOCAL, "model-a")
    bus = RecordingBus()
    ctx = SimpleNamespace(event_bus=bus, run_budget=None)
    got: dict[str, str] = {}

    thread = _blocking_acquire(mgr, "s2", "model-b", got, timeout_s=5.0,
                               ctx=ctx)
    try:
        assert _wait_until(lambda: mgr.snapshot()["waiters"] != [])
    finally:
        held.release()
        thread.join(5)

    assert got.get("s2") == "acquired"
    waiting = [f for k, f in bus.events if k == "lease_waiting"]
    acquired = [f for k, f in bus.events if k == "lease_acquired"]
    assert len(waiting) == 1
    assert len(acquired) == 1

    w = waiting[0]
    assert w["session_id"] == "s2"
    assert w["model_id"] == "model-b"
    assert w["holder_session_id"] == "s1"
    assert w["holder_model"] == "model-a"
    assert w["queue_position"] == 1

    a = acquired[0]
    assert a["session_id"] == "s2"
    assert a["model_id"] == "model-b"
    assert a["waited_s"] >= 0.0


def test_no_events_on_immediate_grant(mgr):
    bus = RecordingBus()
    ctx = SimpleNamespace(event_bus=bus, run_budget=None)
    with session_ctx.use_session(ctx):
        handle = mgr.acquire("s1", LOCAL, "model-a")
        handle.release()
    assert bus.events == []


def test_no_events_for_hosted(mgr):
    bus = RecordingBus()
    ctx = SimpleNamespace(event_bus=bus, run_budget=None)
    with session_ctx.use_session(ctx):
        handle = mgr.acquire("s1", HOSTED, "gpt-4o")
        handle.release()
    assert bus.events == []


# ------------------------------------------------------------ hosted bypass
def test_hosted_bypasses_local_contention(mgr):
    held = mgr.acquire("s1", LOCAL, "model-a")
    try:
        start = time.monotonic()
        hosted = mgr.acquire("s2", HOSTED, "gpt-4o")
        elapsed = time.monotonic() - start
        assert elapsed < 1.0                        # no GPU serialisation
        assert hosted.exclusive is False
        snapshot = mgr.snapshot()
        assert any(rec["hosted"] for rec in snapshot["active_leases"])
        assert snapshot["waiters"] == []
    finally:
        hosted.release()
        held.release()
