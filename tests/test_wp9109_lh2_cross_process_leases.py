"""WP-9109 / Task 9B -- LH2 cross-process device-aware GPU arbitration and
ownership tokens (A5, M9 handoff foundation).

Real multi-process coverage (``multiprocessing``, Linux fork) of the new
``pedacito/leases.py`` surface:

* ``CrossProcessDeviceLease`` -- crash-recoverable file-backed device lease
  keyed by canonical device/pool identity, with ownership tokens (generation +
  UUID + PID + process start time), heartbeats, bounded queue visibility, and
  cancellable waits. No always-on daemon.
* ``canonical_device_url`` -- shared-endpoint alias folding (127.0.0.1 /
  localhost / [::1] / trailing slash / default port / /v1).
* ``ModelLeaseManager`` A5 pool splitting -- disjoint ``gpu_device`` only,
  unknown topology serializes, hosted endpoints never touch the GPU pool.
* ``suspend_for_handoff`` / ``resume_from_handoff`` -- reserved-return-priority
  handoff that prevents self-wait (incl. same-model ``max_concurrency=1``) and
  sibling-tab theft mid-handoff.

Everything is hermetic: no network, no real server, no GPU.
"""
from __future__ import annotations

import multiprocessing
import os
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import leases  # noqa: E402

LOCAL = "http://127.0.0.1:1234/v1"
LOCAL_ALIAS = "http://localhost:1234/v1"
LOCAL_IPV6 = "http://[::1]:1234/v1"
HOSTED = "https://api.openai.com/v1"


def _wait_until(cond, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(0.01)
    return False


# --------------------------------------------------------------------------- #
# canonical_device_url (A5 / LH2 alias folding)
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("alias", [
    "http://127.0.0.1:11434",
    "http://localhost:11434",
    "http://[::1]:11434",
    "http://127.0.0.1:11434/",
    "http://localhost:11434/v1",
    "http://[::1]:11434/v1",
    "http://LOCALHOST:11434/api/v1",
])
def test_canonical_device_url_folds_loopback_aliases(alias):
    assert leases.canonical_device_url(alias) == "http://127.0.0.1:11434"


def test_canonical_device_url_default_port_and_scheme():
    assert leases.canonical_device_url("http://localhost:80") \
        == "http://127.0.0.1"
    assert leases.canonical_device_url("http://127.0.0.1:11434/v1") \
        == "http://127.0.0.1:11434"


def test_canonical_device_url_distinct_ports_remain_distinct():
    assert leases.canonical_device_url("http://127.0.0.1:11434") \
        != leases.canonical_device_url("http://127.0.0.1:11435")


# --------------------------------------------------------------------------- #
# A5 pool splitting (ModelLeaseManager._pool_key / device identity)
# --------------------------------------------------------------------------- #

def test_alias_urls_map_to_same_pool_single_gpu():
    mgr = leases.ModelLeaseManager()          # single_gpu_pool=True (default)
    a = mgr.acquire("s1", LOCAL, "model-a")
    # A different alias of the same backend must serialize on the SAME pool.
    got = {}

    def waiter(url):
        try:
            got["h"] = mgr.acquire("s2", url, "model-b", timeout_s=0.3)
        except TimeoutError:
            got["h"] = "timeout"

    for url in (LOCAL_ALIAS, LOCAL_IPV6):
        t = threading.Thread(target=waiter, args=(url,), daemon=True)
        t.start()
        t.join(timeout=5)
        assert got["h"] == "timeout", f"{url} did not map to the shared pool"
    a.release()


def test_unknown_topology_serializes_to_one_pool():
    mgr = leases.ModelLeaseManager()          # unknown topology -> one pool
    assert mgr._pool_key(LOCAL) == mgr._pool_key("http://127.0.0.1:8000/v1")
    assert mgr._pool_key(LOCAL) == "_gpu_pool"


def test_disjoint_gpu_devices_run_concurrently():
    cfg = SimpleNamespace(gpu_devices={
        "http://127.0.0.1:8000": "gpu0",
        "http://127.0.0.1:8001": "gpu1",
    })
    mgr = leases.ModelLeaseManager(single_gpu_pool=False)
    a = mgr.acquire("s1", "http://127.0.0.1:8000/v1", "model-a", cfg=cfg)
    # gpu1 is a different device: must acquire immediately (concurrent).
    b = mgr.acquire("s2", "http://127.0.0.1:8001/v1", "model-b", cfg=cfg,
                    timeout_s=0.3)
    assert b is not None
    a.release()
    b.release()


def test_same_device_two_servers_still_serialize():
    cfg = SimpleNamespace(gpu_devices={
        "http://127.0.0.1:8000": "gpu0",
        "http://127.0.0.1:8001": "gpu0",      # same device!
    })
    mgr = leases.ModelLeaseManager(single_gpu_pool=False)
    a = mgr.acquire("s1", "http://127.0.0.1:8000/v1", "model-a", cfg=cfg)
    with pytest.raises(TimeoutError):
        mgr.acquire("s2", "http://127.0.0.1:8001/v1", "model-b", cfg=cfg,
                    timeout_s=0.3)
    a.release()


# --------------------------------------------------------------------------- #
# CrossProcessDeviceLease -- same-process unit seams
# --------------------------------------------------------------------------- #

def test_cross_process_token_release_only_clears_its_own_record(tmp_path):
    d = leases.CrossProcessDeviceLease(tmp_path, heartbeat_ttl_s=5.0)
    t_a = d.acquire("pool", session_id="a", server_url=LOCAL,
                    model_id="model-a")
    holder = d.current_holder("pool")
    assert holder["session_id"] == "a"
    assert holder["generation"] == 1
    # A second acquire in the same process instance is idempotent.
    assert d.acquire("pool", session_id="a", server_url=LOCAL,
                     model_id="model-a") == t_a
    assert d.release(t_a) is True
    assert d.current_holder("pool") is None


def test_cross_process_stale_token_never_releases_newer(tmp_path):
    """An old owner token cannot clear a newer reservation (generation guard)."""
    d = leases.CrossProcessDeviceLease(tmp_path, heartbeat_ttl_s=0.2)
    t_a = d.acquire("pool", session_id="a", server_url=LOCAL,
                    model_id="model-a")
    # Simulate A dying (heartbeat stopped + dead PID on disk).
    d._stop_heartbeat(t_a)
    rec_path = d._record_path(d._pool_hash("pool"))
    rec = d._read_record(rec_path)
    rec["pid"] = 999_999_999
    d._write_record(rec_path, rec)
    d2 = leases.CrossProcessDeviceLease(tmp_path, heartbeat_ttl_s=0.2)
    t_b = d2.acquire("pool", session_id="b", server_url=LOCAL,
                     model_id="model-b", timeout_s=5.0)
    assert t_b != t_a
    assert d2.current_holder("pool")["token"] == t_b
    assert d2.current_holder("pool")["generation"] == 2
    # A's stale release must NOT clear B's reservation.
    assert d.release(t_a) is False
    assert d2.current_holder("pool")["token"] == t_b
    d2.release(t_b)


# --------------------------------------------------------------------------- #
# Real multi-process coordination
# --------------------------------------------------------------------------- #

def _worker_hold(lease_dir, pool_key, ready_q, release_q):
    d = leases.CrossProcessDeviceLease(lease_dir, heartbeat_ttl_s=30.0)
    token = d.acquire(pool_key, session_id="proc-a", server_url=LOCAL,
                      model_id="model-a", timeout_s=30)
    ready_q.put(token)
    release_q.get(timeout=30)
    d.release(token)


def _worker_wait_cancel(lease_dir, pool_key, started_q, cancel_event, result_q):
    d = leases.CrossProcessDeviceLease(lease_dir, heartbeat_ttl_s=30.0)
    started_q.put("starting")
    try:
        d.acquire(pool_key, session_id="proc-b", server_url=LOCAL,
                  model_id="model-b", timeout_s=30, cancel_event=cancel_event)
        result_q.put("acquired")
    except RuntimeError as exc:
        result_q.put(f"cancelled:{exc}")


def _cleanup_procs(*procs) -> None:
    for p in procs:
        if p is None:
            continue
        try:
            if p.is_alive():
                p.terminate()
                p.join(timeout=2)
            if p.is_alive():
                p.kill()
                p.join(timeout=2)
        except Exception:
            pass


def test_two_processes_hold_wait_cancel_no_midstream_eviction(tmp_path):
    """A holds the GPU; B waits with bounded visibility and cancels cleanly;
    A is never evicted mid-stream."""
    lease_dir = str(tmp_path)
    ready_q: multiprocessing.Queue = multiprocessing.Queue()
    release_q: multiprocessing.Queue = multiprocessing.Queue()
    started_q: multiprocessing.Queue = multiprocessing.Queue()
    result_q: multiprocessing.Queue = multiprocessing.Queue()
    cancel_event = multiprocessing.Event()

    a = multiprocessing.Process(
        target=_worker_hold, args=(lease_dir, "pool", ready_q, release_q), daemon=True)
    b = multiprocessing.Process(
        target=_worker_wait_cancel,
        args=(lease_dir, "pool", started_q, cancel_event, result_q), daemon=True)
    try:
        a.start()
        a_token = ready_q.get(timeout=15)

        b.start()
        assert started_q.get(timeout=15) == "starting"

        # Bounded queue visibility: we can see exactly who holds the pool, and B
        # must NOT have evicted A.
        d = leases.CrossProcessDeviceLease(lease_dir, heartbeat_ttl_s=30.0)
        assert _wait_until(lambda: d.current_holder("pool") is not None)
        holder = d.current_holder("pool")
        assert holder["session_id"] == "proc-a"
        assert holder["token"] == a_token
        time.sleep(0.3)                      # let B enter its wait loop
        assert result_q.empty(), "B acquired while A still held the GPU"

        cancel_event.set()
        result = result_q.get(timeout=15)
        assert result.startswith("cancelled:"), result
        # A still holds -- no mid-stream eviction.
        assert d.current_holder("pool")["token"] == a_token

        release_q.put("release")
        a.join(timeout=10)
        b.join(timeout=10)
        assert not a.is_alive() and not b.is_alive()
        assert _wait_until(lambda: d.current_holder("pool") is None)
    finally:
        _cleanup_procs(a, b)


def _worker_crash(lease_dir, pool_key, token_file):
    d = leases.CrossProcessDeviceLease(lease_dir, heartbeat_ttl_s=0.5)
    token = d.acquire(pool_key, session_id="proc-a", server_url=LOCAL,
                      model_id="model-a", timeout_s=30)
    # A file (not a Queue) avoids the async feeder race with os._exit below.
    Path(token_file).write_text(token, encoding="utf-8")
    os._exit(0)                          # hard crash, no release()


def test_process_crash_is_recovered_cleanly(tmp_path):
    lease_dir = str(tmp_path)
    token_file = tmp_path / "token-a"
    a = multiprocessing.Process(
        target=_worker_crash, args=(lease_dir, "pool", str(token_file)), daemon=True)
    try:
        a.start()
        a.join(timeout=15)
        assert not a.is_alive()
    finally:
        _cleanup_procs(a)
    a_token = token_file.read_text(encoding="utf-8")

    # B (a fresh cooperating process) recovers the stale lease without wedging.
    d = leases.CrossProcessDeviceLease(lease_dir, heartbeat_ttl_s=0.5)
    token = d.acquire("pool", session_id="proc-b", server_url=LOCAL,
                      model_id="model-b", timeout_s=10)
    holder = d.current_holder("pool")
    assert holder["session_id"] == "proc-b"
    assert holder["token"] == token
    assert token != a_token
    assert holder["generation"] == 2       # recovered, not a fresh 1
    # A's stale token cannot release B's newer reservation.
    assert d.release(a_token) is False
    assert d.current_holder("pool")["token"] == token
    d.release(token)


def test_stale_owner_token_from_old_process_never_releases(tmp_path):
    """Cross-process: proc A's leftover release token never clears proc B's
    newer reservation."""
    lease_dir = str(tmp_path)
    token_file = tmp_path / "token-a"
    a = multiprocessing.Process(
        target=_worker_crash, args=(lease_dir, "pool", str(token_file)), daemon=True)
    try:
        a.start()
        a.join(timeout=15)
    finally:
        _cleanup_procs(a)
    a_token = token_file.read_text(encoding="utf-8")

    d = leases.CrossProcessDeviceLease(lease_dir, heartbeat_ttl_s=0.5)
    t_b = d.acquire("pool", session_id="proc-b", server_url=LOCAL,
                    model_id="model-b", timeout_s=10)
    assert t_b != a_token
    # proc A's stale release (as if its leftover cleanup ran) is a no-op.
    assert d.release(a_token) is False
    assert d.current_holder("pool")["token"] == t_b
    d.release(t_b)


def test_alias_urls_share_one_cross_process_record(tmp_path):
    """127.0.0.1 / localhost / [::1] coordinate on the SAME on-disk record."""
    lease_dir = str(tmp_path)
    ready_q = multiprocessing.Queue()
    release_q = multiprocessing.Queue()
    a = multiprocessing.Process(
        target=_worker_hold,
        args=(lease_dir, "http://127.0.0.1:11434", ready_q, release_q), daemon=True)
    try:
        a.start()
        ready_q.get(timeout=15)

        d = leases.CrossProcessDeviceLease(lease_dir, heartbeat_ttl_s=30.0)
        # The alias spells a different URL but must hit the same pool record.
        with pytest.raises(TimeoutError):
            d.acquire("http://localhost:11434", session_id="b", server_url=LOCAL,
                      model_id="model-b", timeout_s=0.3)
        with pytest.raises(TimeoutError):
            d.acquire("http://[::1]:11434", session_id="b", server_url=LOCAL,
                      model_id="model-b", timeout_s=0.3)
        release_q.put("release")
        a.join(timeout=10)
    finally:
        _cleanup_procs(a)


# --------------------------------------------------------------------------- #
# ModelLeaseManager cross-process integration
# --------------------------------------------------------------------------- #

def _worker_manager_hold(lease_dir, pool_key, ready_q, release_q):
    mgr = leases.ModelLeaseManager(cross_process=True, lease_dir=lease_dir)
    handle = mgr.acquire("proc-a", pool_key, "model-a", timeout_s=10)
    ready_q.put(handle.lease_id)
    release_q.get(timeout=30)
    handle.release()


def test_manager_cross_process_two_managers_serialize(tmp_path):
    """Two ModelLeaseManager instances (same lease dir) arbitrate the device."""
    lease_dir = str(tmp_path)
    mgr1 = leases.ModelLeaseManager(cross_process=True, lease_dir=lease_dir)
    a = mgr1.acquire("s1", LOCAL, "model-a")
    mgr2 = leases.ModelLeaseManager(cross_process=True, lease_dir=lease_dir)
    with pytest.raises(TimeoutError):
        mgr2.acquire("s2", LOCAL, "model-b", timeout_s=0.3)
    a.release()
    b = mgr2.acquire("s2", LOCAL, "model-b", timeout_s=5)
    assert b is not None
    b.release()


def test_manager_cross_process_real_processes_serialize(tmp_path):
    """A real OS process holding the device blocks another process's manager."""
    lease_dir = str(tmp_path)
    ready_q = multiprocessing.Queue()
    release_q = multiprocessing.Queue()
    a = multiprocessing.Process(
        target=_worker_manager_hold, args=(lease_dir, LOCAL, ready_q, release_q), daemon=True)
    try:
        a.start()
        assert ready_q.get(timeout=15)
        mgr = leases.ModelLeaseManager(cross_process=True, lease_dir=lease_dir)
        with pytest.raises(TimeoutError):
            mgr.acquire("s2", LOCAL, "model-b", timeout_s=0.4)
        release_q.put("release")
        a.join(timeout=10)
        assert not a.is_alive()
    finally:
        _cleanup_procs(a)
    b = mgr.acquire("s2", LOCAL, "model-b", timeout_s=10)
    assert b is not None
    b.release()


# --------------------------------------------------------------------------- #
# suspend_for_handoff / resume_from_handoff (M9)
# --------------------------------------------------------------------------- #

def test_handoff_prevents_self_wait_same_model_mc1_and_sibling_theft():
    mgr = leases.ModelLeaseManager()
    cfg = SimpleNamespace(max_concurrency=1)
    parent = mgr.acquire("parent", LOCAL, "model-x", cfg=cfg)

    ticket = mgr.suspend_for_handoff(parent,
                                     child_key=leases.ModelKey(LOCAL, "model-x"))

    sibling = {}
    sibling_acquired = threading.Event()

    def steal():
        sibling["h"] = mgr.acquire("sibling", LOCAL, "model-y", cfg=cfg,
                                   timeout_s=5)
        sibling_acquired.set()

    t = threading.Thread(target=steal, daemon=True)
    t.start()

    # Same-model child under max_concurrency=1 does NOT deadlock: the parent
    # suspended its slot for the child.
    child = ticket.acquire_child("child", leases.ModelKey(LOCAL, "model-x"),
                                 cfg=cfg, timeout_s=5)
    assert child.key.model_id == "model-x"

    # The unrelated sibling is parked behind the reserved slot, not granted.
    assert _wait_until(lambda: mgr.wait_state("sibling") is not None)
    assert not sibling_acquired.is_set(), "sibling stole the GPU mid-handoff"
    assert "h" not in sibling

    child.release()

    parent2 = mgr.resume_from_handoff(ticket)
    assert parent2.key.model_id == "model-x"
    assert not sibling_acquired.is_set(), \
        "sibling jumped the parent's reserved return"

    parent2.release()
    t.join(timeout=5)
    assert sibling_acquired.is_set(), "sibling never acquired after handoff"
    assert isinstance(sibling["h"], leases.LeaseHandle)
    sibling["h"].release()


def test_handoff_abort_clears_reservation_and_releases():
    mgr = leases.ModelLeaseManager()
    cfg = SimpleNamespace(max_concurrency=1)
    parent = mgr.acquire("parent", LOCAL, "model-x", cfg=cfg)
    ticket = mgr.suspend_for_handoff(parent,
                                     child_key=leases.ModelKey(LOCAL, "model-x"))
    child = ticket.acquire_child("child", leases.ModelKey(LOCAL, "model-x"),
                                 cfg=cfg, timeout_s=5)
    assert child.key.model_id == "model-x"
    ticket.abort()                       # unwinds: releases child, clears slot
    assert mgr.snapshot()["handoffs"] == []
    assert not any(r["model_id"] == "model-x"
                   for r in mgr.snapshot()["active_leases"])
    # The pool is free again for a fresh sibling.
    sib = mgr.acquire("sibling", LOCAL, "model-y", cfg=cfg, timeout_s=5)
    assert sib is not None
    sib.release()


def test_handoff_exclusive_parent_refused():
    mgr = leases.ModelLeaseManager()
    parent = mgr.acquire("parent", LOCAL, "model-x", exclusive=True)
    with pytest.raises(ValueError):
        mgr.suspend_for_handoff(parent)
    parent.release()


def test_eviction_guard_contract_signature():
    mgr = leases.ModelLeaseManager()
    key = leases.ModelKey(LOCAL, "model-a")
    with mgr.eviction_guard(key) as allowed:
        assert allowed is True
        assert not mgr.can_evict(LOCAL, "model-a")
    assert mgr.can_evict(LOCAL, "model-a")
    # server_wide guards the whole server.
    with mgr.eviction_guard(key, server_wide=True) as allowed:
        assert allowed is True
        assert not mgr.can_evict(LOCAL, "any-model")


# --------------------------------------------------------------------------- #
# Hosted endpoints never touch the local GPU pool
# --------------------------------------------------------------------------- #

def test_hosted_acquire_proceeds_immediately_without_gpu_wait():
    mgr = leases.ModelLeaseManager()
    holder = mgr.acquire("local", LOCAL, "model-a")
    start = time.monotonic()
    hosted = mgr.acquire("hosted", HOSTED, "gpt-x", timeout_s=5)
    elapsed = time.monotonic() - start
    assert hosted is not None
    assert elapsed < 0.2, "hosted call waited on the local GPU pool"
    snap = mgr.snapshot()
    hosted_rec = next(r for r in snap["active_leases"]
                      if r["lease_id"] == hosted.lease_id)
    assert hosted_rec["hosted"] is True
    holder.release()
    hosted.release()


def test_handoff_ticket_state_and_snapshot_visibility():
    mgr = leases.ModelLeaseManager()
    parent = mgr.acquire("parent", LOCAL, "model-x")
    ticket = mgr.suspend_for_handoff(parent)
    assert ticket.state == leases.HandoffState.SUSPENDING_PARENT.value
    snap = mgr.snapshot()
    assert snap["handoffs"][0]["ticket_id"] == ticket.ticket_id
    assert snap["handoffs"][0]["parent_session_id"] == "parent"
    child = ticket.acquire_child("child", leases.ModelKey(LOCAL, "model-y"),
                                 timeout_s=5)
    assert child.key.model_id == "model-y"
    child.release()
    parent2 = ticket.resume_parent()
    assert parent2.key.model_id == "model-x"
    assert mgr.snapshot()["handoffs"] == []
    parent2.release()


# --------------------------------------------------------------------------- #
# LH2 production default + split-device handoff pool-key preservation (9B)
# --------------------------------------------------------------------------- #

def test_default_lease_manager_enables_cross_process():
    """The process-default lease manager arbitrates across OS processes by
    default (LH2): a CrossProcessDeviceLease is wired, never disabled in
    production."""
    try:
        mgr = leases.default_lease_manager()
        assert mgr._device_lease is not None
    finally:
        leases.reset_default_lease_manager()


def test_handoff_resume_preserves_split_device_pool_key():
    """resume_parent() must reclaim the SAME split-device pool ("device:gpu0")
    the parent handed off, not a fresh "http://127.0.0.1:8080" pool -- which
    would let a sibling on the shared device steal GPU0 while the parent
    resumes (A5 sibling theft)."""
    cfg = SimpleNamespace(gpu_devices={
        "http://127.0.0.1:8080": "gpu0",
        "http://127.0.0.1:8081": "gpu0",      # same device
    })
    mgr = leases.ModelLeaseManager(single_gpu_pool=False)
    parent = mgr.acquire("parent", "http://127.0.0.1:8080/v1", "model-x",
                         cfg=cfg)
    ticket = mgr.suspend_for_handoff(
        parent, child_key=leases.ModelKey("http://127.0.0.1:8080/v1",
                                          "model-y"))
    child = ticket.acquire_child(
        "child", leases.ModelKey("http://127.0.0.1:8080/v1", "model-y"),
        cfg=cfg, timeout_s=5)
    child.release()

    parent2 = ticket.resume_parent()
    assert parent2.key.model_id == "model-x"

    # A sibling on the SAME device (8081 -> gpu0) must still serialize: the
    # resumed parent holds "device:gpu0", so the sibling times out instead of
    # stealing the GPU.
    with pytest.raises(TimeoutError):
        mgr.acquire("sibling", "http://127.0.0.1:8081/v1", "model-z",
                    cfg=cfg, timeout_s=0.3)

    parent2.release()
    # Once released, the sibling can acquire the shared device normally.
    sib = mgr.acquire("sibling", "http://127.0.0.1:8081/v1", "model-z",
                      cfg=cfg, timeout_s=5)
    assert sib is not None
    sib.release()
