"""WP-9313 (13B): Headroom-bounded context sizing, lease ownership
reconciliation, and billing/reservation reconciliation on OOM / lost response /
server restart.

Uses real ``ModelLeaseManager`` / ``CrossProcessDeviceLease``, real
``BillingLedger`` / ``RunBudget``, and real loopback HTTP servers
(``LoopbackMultiProviderServer`` / ``LocalHTTPServer``).
"""
from __future__ import annotations

import json
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import billing, leases, session_ctx  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.leases import (  # noqa: E402
    CrossProcessDeviceLease,
    LeaseLostError,
    LeasePriority,
    ModelLeaseManager,
    bound_context_by_headroom,
    reconcile_lease_ownership,
)
from pedacito.llm import LLMClient, LLMError  # noqa: E402
from pedacito.llm.errors import BudgetExceeded, RunCancelledError  # noqa: E402
from pedacito.llm.transports import local as local_transport  # noqa: E402
from pedacito.local_server import LocalHTTPServer  # noqa: E402
from tests.helpers.v092_harnesses import LoopbackMultiProviderServer  # noqa: E402

LOCAL = "http://127.0.0.1:1234/v1"


@pytest.fixture(autouse=True)
def _reset_leases_and_readiness():
    leases.reset_default_lease_manager()
    local_transport.invalidate_readiness("*", reason="test_setup")
    yield
    leases.reset_default_lease_manager()
    local_transport.invalidate_readiness("*", reason="test_teardown")


def _local_cfg(base_url: str, *, headroom_v2: bool = True,
               context_tokens: int = 16384) -> Config:
    cfg = Config()
    cfg.base_url = base_url
    cfg.model = "qwen3-8b-q4"
    cfg.active_tier = "tiny"
    cfg.api_key = ""
    cfg.context_tokens = context_tokens
    cfg.reserve_tokens = 1024
    cfg.max_tokens_answer = 512
    cfg.timeout = 20.0
    cfg.inference_headroom_v2 = headroom_v2
    cfg.log_events = False
    cfg.log_sessions = False
    cfg.use_memory = False
    cfg.use_skills = False
    cfg.allow_mcp = False
    cfg.git_context = False
    cfg.auto_fit = False
    return cfg


def _hosted_cfg(base_url: str, *, headroom_v2: bool = True,
                price_in: float = 10.0, price_out: float = 30.0) -> Config:
    cfg = Config()
    cfg.base_url = base_url
    cfg.model = "gpt-mock"
    cfg.provider = "openai"
    cfg.active_tier = "hosted"
    cfg.api_key = "sk-wp9313-test"
    cfg.price_input_per_mtok = price_in
    cfg.price_output_per_mtok = price_out
    cfg.sources = {
        "price_input_per_mtok": "config file",
        "price_output_per_mtok": "config file",
    }
    cfg.context_tokens = 16384
    cfg.timeout = 5.0
    cfg.inference_headroom_v2 = headroom_v2
    cfg.log_events = False
    cfg.log_sessions = False
    cfg.use_memory = False
    cfg.use_skills = False
    cfg.allow_mcp = False
    cfg.git_context = False
    cfg.auto_fit = False
    return cfg


def _wait_until(pred, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.01)
    return bool(pred())


# ===========================================================================
# 1. Warm vs cold headroom context clamping
# ===========================================================================

def test_bound_context_by_headroom_warm_vs_cold_clamping():
    # Warm: weights already resident and excluded from free_vram_mb (2048 MB).
    warm = bound_context_by_headroom(
        32768,
        free_vram_mb=2048.0,
        kv_mb_per_1k=128.0,
        min_ctx=2048,
        warm=True,
        model_weights_mb=4096.0,
    )
    assert warm["clamped"] is True
    assert warm["context_window"] == 16000
    assert warm["context_window"] * 128.0 / 1000.0 <= 2048.0
    assert "headroom" in warm["reason"]

    # Cold with 5120 MB free and 4096 MB weights -> only 1024 MB left for KV.
    cold = bound_context_by_headroom(
        32768,
        free_vram_mb=5120.0,
        kv_mb_per_1k=128.0,
        min_ctx=2048,
        warm=False,
        model_weights_mb=4096.0,
    )
    assert cold["clamped"] is True
    assert cold["context_window"] == 8000
    assert cold["reason"] == "cold_headroom_clamped"
    assert cold["context_window"] * 128.0 / 1000.0 <= (5120.0 - 4096.0)

    # Same 5120 MB when already warm fits the full 32768 window (no double count).
    warm_same = bound_context_by_headroom(
        32768,
        free_vram_mb=5120.0,
        kv_mb_per_1k=128.0,
        min_ctx=2048,
        warm=True,
        model_weights_mb=4096.0,
    )
    assert warm_same == {
        "context_window": 32768,
        "clamped": False,
        "reason": "within_headroom",
    }

    # Fractional free VRAM never rounds up above measured headroom.
    odd = bound_context_by_headroom(
        16384, free_vram_mb=333.3, kv_mb_per_1k=128.0, min_ctx=2048
    )
    assert odd["clamped"] is True
    assert 2048 <= odd["context_window"] <= 2603
    assert odd["context_window"] * 128.0 / 1000.0 <= 333.3

    # Missing VRAM telemetry abstains safely.
    none_res = bound_context_by_headroom(16384, free_vram_mb=None)
    assert none_res == {
        "context_window": 16384,
        "clamped": False,
        "reason": "no_vram_telemetry",
    }

    # Critically low headroom clamps to min_ctx floor (never expands below-min req).
    floor_res = bound_context_by_headroom(
        16384, free_vram_mb=64.0, kv_mb_per_1k=128.0, min_ctx=2048
    )
    assert floor_res == {
        "context_window": 2048,
        "clamped": True,
        "reason": "min_ctx_floor",
    }
    small_req = bound_context_by_headroom(
        1024, free_vram_mb=64.0, kv_mb_per_1k=128.0, min_ctx=2048
    )
    assert small_req["context_window"] == 1024
    assert small_req["clamped"] is False


def test_client_headroom_sizing_warm_vs_cold_with_loopback_server():
    with LoopbackMultiProviderServer() as srv:
        # Cold client: 4608 MB free, 4096 MB weights -> 512 MB KV headroom -> 4000 ctx
        cold_cfg = _local_cfg(srv.openai_base_url, headroom_v2=True, context_tokens=16384)
        cold_cfg._free_vram_mb = 4608.0
        cold_cfg.model_size_bytes = 4096 * 1024 * 1024
        cold_cfg._model_warm = False
        cold_client = LLMClient(cold_cfg)
        cold_client.echo_stream = False
        assert cold_client.context_tokens == 4000

        srv.enqueue({"text": "ok-cold"})
        out = cold_client.chat([{"role": "user", "content": "hi"}], max_tokens=8192, stream=False)
        assert out == "ok-cold"
        reqs = srv.requests_for("openai")
        assert len(reqs) == 1
        assert reqs[0]["body"]["max_tokens"] < 4000

        # Warm client with the same 4608 MB free -> weights already resident -> full 16384 ctx
        warm_cfg = _local_cfg(srv.openai_base_url, headroom_v2=True, context_tokens=16384)
        warm_cfg._free_vram_mb = 4608.0
        warm_cfg.model_size_bytes = 4096 * 1024 * 1024
        warm_cfg._model_warm = True
        warm_client = LLMClient(warm_cfg)
        assert warm_client.context_tokens == 16384


# ===========================================================================
# 2. Contention & suspend ordering (no stolen live lease)
# ===========================================================================

def test_reconcile_lease_ownership_never_steals_live_lease_and_no_double_release(tmp_path):
    lease_dir = tmp_path / "leases"
    mgr = ModelLeaseManager(cross_process=True, lease_dir=lease_dir)
    mgr.pin(LOCAL, "model-a")
    h1 = mgr.acquire("s1", LOCAL, "model-a", timeout_s=5.0)

    # Live lease is verified owned and NOT released or stolen.
    res = reconcile_lease_ownership(mgr, h1, reason="verify")
    assert res["owned"] is True
    assert res["released"] is False
    assert res["stale"] is False
    assert res["lost"] is False
    assert res["pins_preserved"] is True
    assert not mgr.can_evict(LOCAL, "model-a")

    # Mismatched holder handle cannot steal s1's live lease.
    spoof = leases.LeaseHandle(
        lease_id=h1.lease_id,
        session_id="intruder",
        key=h1.key,
        priority=h1.priority,
        exclusive=False,
        do_not_evict=False,
        pinned=False,
        acquired_at=h1.acquired_at,
        _manager=mgr,
    )
    spoof_res = reconcile_lease_ownership(mgr, spoof, reason="steal_attempt")
    assert spoof_res["owned"] is False
    assert spoof_res["released"] is False
    assert spoof_res["reason"] == "steal_attempt"
    h1.verify()  # still live for s1

    # Simulate another process holding the disk record (or token revoked on disk).
    pool_key = mgr._pool_key(LOCAL, None)
    assert mgr._device_lease.revoke(pool_key) is True
    other_dev = CrossProcessDeviceLease(lease_dir)
    other_tok = other_dev.acquire(
        pool_key, session_id="other-live-proc",
        server_url=LOCAL, model_id="model-b", timeout_s=2.0,
    )

    lost_res = reconcile_lease_ownership(mgr, h1, reason="lost_server")
    assert lost_res["owned"] is False
    assert lost_res["released"] is True
    assert lost_res["stale"] is True
    assert lost_res["lost"] is True
    assert lost_res["pins_preserved"] is True
    # Other live process's disk lock must NOT have been touched/stolen!
    other_dev.verify_ownership(other_tok)
    # Pin must still be preserved!
    assert not mgr.can_evict(LOCAL, "model-a")

    # Second reconciliation must NOT double-release.
    again = reconcile_lease_ownership(mgr, h1, reason="lost_server")
    assert again["owned"] is False
    assert again["released"] is False
    assert again["already_released"] is True

    other_dev.release(other_tok)


def test_reconcile_lease_ownership_preserves_queue_and_suspend_ordering():
    mgr = ModelLeaseManager()
    h_parent = mgr.acquire("parent", LOCAL, "model-a", timeout_s=5.0)
    ticket = mgr.suspend_for_handoff(h_parent)

    # Unrelated sibling for model-b queues behind the suspended handoff.
    order: list[str] = []
    sib_done = threading.Event()

    def sibling():
        h = mgr.acquire("sibling", LOCAL, "model-b", timeout_s=5.0)
        order.append("sibling")
        h.release()
        sib_done.set()

    tsib = threading.Thread(target=sibling)
    tsib.start()
    assert _wait_until(lambda: mgr.snapshot()["waiters"] != [])

    # Reconciling the suspended parent handle must NOT break handoff or let sibling jump.
    parent_chk = reconcile_lease_ownership(mgr, h_parent, reason="handoff_check")
    assert parent_chk["already_released"] is True
    assert parent_chk["released"] is False
    assert order == []

    h_child = ticket.acquire_child("child", timeout_s=5.0)
    assert reconcile_lease_ownership(mgr, h_child, reason="verify")["owned"] is True

    # Simulate lost child lease -> releasing child preserves handoff reservation so
    # sibling STILL cannot jump ahead of parent resume!
    mgr._leases[h_child.lease_id].lost = True
    child_rec = reconcile_lease_ownership(mgr, h_child, reason="oom")
    assert child_rec["released"] is True
    assert child_rec["lost"] is True
    time.sleep(0.05)
    assert order == []

    # Parent resumes first, then releases, then sibling acquires.
    resumed_parent = ticket.resume_parent(timeout_s=5.0)
    order.append("parent_resumed")
    resumed_parent.release()
    assert sib_done.wait(timeout=5.0)
    tsib.join(timeout=2.0)
    assert order == ["parent_resumed", "sibling"]

    # Also verify waiter queue priority ordering when a stale holder is released.
    h_hold = mgr.acquire("holder", LOCAL, "model-a", timeout_s=5.0)
    q_order: list[str] = []

    def waiter(sid: str, model: str, prio: LeasePriority):
        h = mgr.acquire(sid, LOCAL, model, priority=prio, timeout_s=5.0)
        q_order.append(sid)
        h.release()

    t_low = threading.Thread(target=waiter, args=("low", "model-b", LeasePriority.LOW))
    t_high = threading.Thread(target=waiter, args=("high", "model-c", LeasePriority.HIGH))
    t_low.start()
    assert _wait_until(lambda: len(mgr.snapshot()["waiters"]) == 1)
    t_high.start()
    assert _wait_until(lambda: len(mgr.snapshot()["waiters"]) == 2)

    mgr._leases[h_hold.lease_id].lost = True
    assert reconcile_lease_ownership(mgr, h_hold, reason="stale")["released"] is True
    t_low.join(timeout=5.0)
    t_high.join(timeout=5.0)
    assert q_order == ["high", "low"]


# ===========================================================================
# 3. OOM / lost response / server restart reconciling reservation & lease
# ===========================================================================

def test_oom_reconciles_reservation_and_lease_before_bounded_retry(tmp_path, monkeypatch):
    lease_dir = tmp_path / "leases"
    mgr = ModelLeaseManager(cross_process=True, lease_dir=lease_dir)
    leases._default_manager = mgr

    with LoopbackMultiProviderServer() as srv:
        mgr.pin(srv.openai_base_url, "qwen3-8b-q4")
        handle = mgr.acquire("sess-oom", srv.openai_base_url, "qwen3-8b-q4", timeout_s=5.0)

        srv.enqueue(
            {"status": 500, "body": {"error": {"message": "CUDA out of memory during kv alloc"}}},
            {"text": "Recovered with smaller context"},
        )
        cfg = _local_cfg(srv.openai_base_url, headroom_v2=True, context_tokens=16384)
        cfg._free_vram_mb = 2048.0
        cfg._lease_handle = handle
        cfg.session_id = "sess-oom"

        ledger = billing.create_task_ledger(
            "wp9313-oom", max_cost_usd=1.0, strict=True, workspace_root=tmp_path
        )
        rb = session_ctx.RunBudget(max_cost_usd=1.0)
        ctx = session_ctx.SessionContext(session_id="sess-oom", run_budget=rb)
        client = LLMClient(cfg)
        client.echo_stream = False
        monkeypatch.setattr(client, "_sleep_cancelable", lambda *_a, **_kw: None)

        events: list[str] = []
        orig_reconcile_res = client.reconcile_reservation
        orig_reconcile_lease = client._reconcile_device_lease

        def spy_res(*a, **kw):
            events.append("reconcile_reservation")
            return orig_reconcile_res(*a, **kw)

        def spy_lease(*a, **kw):
            events.append(f"reconcile_lease:{kw.get('reason', '')}")
            return orig_reconcile_lease(*a, **kw)

        monkeypatch.setattr(client, "reconcile_reservation", spy_res)
        monkeypatch.setattr(client, "_reconcile_device_lease", spy_lease)

        with session_ctx.use_session(ctx), billing.use_ledger(ledger, cfg):
            reply = client.chat(
                [{"role": "user", "content": "hello"}],
                max_tokens=12000,
                stream=False,
            )

        assert reply == "Recovered with smaller context"
        reqs = srv.requests_for("openai")
        assert len(reqs) == 2
        assert reqs[1]["body"]["max_tokens"] < reqs[0]["body"]["max_tokens"]
        assert client.context_tokens <= 8192
        assert events[0] == "reconcile_lease:pre_attempt"
        assert "reconcile_reservation" in events
        assert "reconcile_lease:oom" in events
        assert events.index("reconcile_reservation") < events.index("reconcile_lease:oom")

        # Reservation settled cleanly, pins preserved, live lease still held.
        snap = ledger.snapshot()
        assert snap["active_reservations"] == 0
        assert snap["ambiguous_liability_usd"] == 0.0
        assert rb.reserved_usd == 0.0
        assert not mgr.can_evict(srv.openai_base_url, "qwen3-8b-q4")
        handle.verify()
        handle.release()


def test_server_restart_invalidates_readiness_reconciles_and_retries(tmp_path, monkeypatch):
    lease_dir = tmp_path / "leases"
    mgr = ModelLeaseManager(cross_process=True, lease_dir=lease_dir)
    leases._default_manager = mgr

    calls = {"n": 0}
    seen_max_tokens: list[int] = []

    class RestartHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            return None

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b"{}"
            payload = json.loads(raw.decode("utf-8"))
            seen_max_tokens.append(int(payload.get("max_tokens") or 0))
            calls["n"] += 1
            if calls["n"] == 1:
                # Drop connection abruptly to simulate server restart mid-request.
                self.close_connection = True
                try:
                    self.connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                self.connection.close()
                return
            body = json.dumps({
                "id": "chatcmpl-restart",
                "model": "qwen3-8b-q4",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "restarted ok"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 2},
            }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = LocalHTTPServer(("127.0.0.1", 0), RestartHandler)
    srv.daemon_threads = True
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        base_url = f"http://127.0.0.1:{srv.server_port}/v1"
        mgr.pin(base_url, "qwen3-8b-q4")
        handle = mgr.acquire("sess-restart", base_url, "qwen3-8b-q4", timeout_s=5.0)
        cfg = _local_cfg(base_url, headroom_v2=True, context_tokens=16384)
        cfg._free_vram_mb = 4096.0
        cfg._lease_handle = handle

        invalidated: list[str] = []
        orig_inv = local_transport.invalidate_readiness
        monkeypatch.setattr(
            local_transport,
            "invalidate_readiness",
            lambda url, model=None, *, reason="": invalidated.append(reason) or orig_inv(url, model, reason=reason),
        )

        ledger = billing.create_task_ledger(
            "wp9313-restart", max_cost_usd=1.0, strict=True, workspace_root=tmp_path
        )
        client = LLMClient(cfg)
        client.echo_stream = False
        monkeypatch.setattr(client, "_sleep_cancelable", lambda *_a, **_kw: None)

        with billing.use_ledger(ledger, cfg):
            out = client.chat(
                [{"role": "user", "content": "hi"}],
                max_tokens=12000,
                stream=False,
            )

        assert out == "restarted ok"
        assert calls["n"] == 2
        assert seen_max_tokens[1] < seen_max_tokens[0]
        assert not mgr.can_evict(base_url, "qwen3-8b-q4")
        assert ledger.snapshot()["active_reservations"] == 0
        assert ledger.snapshot()["ambiguous_liability_usd"] == 0.0
        assert invalidated
        handle.release()
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(2.0)


def test_lost_lease_aborts_oom_retry_and_accepted_side_effects_never_replay(tmp_path, monkeypatch):
    lease_dir = tmp_path / "leases"
    mgr = ModelLeaseManager(cross_process=True, lease_dir=lease_dir)
    leases._default_manager = mgr

    with LoopbackMultiProviderServer() as srv:
        handle = mgr.acquire("sess-lost", srv.openai_base_url, "qwen3-8b-q4", timeout_s=5.0)
        cfg = _local_cfg(srv.openai_base_url, headroom_v2=True, context_tokens=16384)
        cfg._free_vram_mb = 2048.0
        cfg._lease_handle = handle
        client = LLMClient(cfg)
        client.echo_stream = False
        monkeypatch.setattr(client, "_sleep_cancelable", lambda *_a, **_kw: None)

        pool_key = mgr._pool_key(srv.openai_base_url, cfg)

        def fail_oom_and_revoke(*_a, **_kw):
            mgr._device_lease.revoke(pool_key)
            raise LLMError("Server returned 500: CUDA out of memory")

        with pytest.raises(LeaseLostError):
            client._execute_with_retry(fail_oom_and_revoke, [{"role": "user", "content": "hi"}], 512)
        assert srv.requests_for("openai") == []
        assert handle.lease_id not in mgr._leases

        # Accepted side effects / committed tokens must NEVER replay.
        attempts = {"n": 0}

        def fail_committed(*_a, **_kw):
            attempts["n"] += 1
            err = LLMError("stream dropped mid-reply")
            err.tokens_committed = True
            err.retryable = True
            raise err

        with pytest.raises(LLMError):
            client._execute_with_retry(fail_committed, [{"role": "user", "content": "hi"}], 512)
        assert attempts["n"] == 1


# ===========================================================================
# 4. Cancellation & uncertain billing reconciliation (receipts + requests)
# ===========================================================================

def test_lost_response_hosted_strict_retains_ambiguous_liability_in_receipt(tmp_path, monkeypatch):
    req_count = {"n": 0}

    class DropAfterAcceptHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            return None

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            _ = self.rfile.read(length) if length else b"{}"
            req_count["n"] += 1
            # Post-accept disconnect: server received payload then closed socket.
            self.close_connection = True
            try:
                self.connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            self.connection.close()

    srv = LocalHTTPServer(("127.0.0.1", 0), DropAfterAcceptHandler)
    srv.daemon_threads = True
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        base_url = f"http://127.0.0.1:{srv.server_port}/v1"
        cfg = _hosted_cfg(base_url, headroom_v2=True, price_in=10.0, price_out=30.0)
        # Cap allows 1 attempt (~$0.015), NOT 2!
        ledger = billing.create_task_ledger(
            "wp9313-lost-hosted", max_cost_usd=0.02, strict=True, workspace_root=tmp_path
        )
        rb = session_ctx.RunBudget(max_cost_usd=0.02)
        ctx = session_ctx.SessionContext(session_id="sess-hosted-lost", run_budget=rb)
        client = LLMClient(cfg)
        client.echo_stream = False
        monkeypatch.setattr(client, "_sleep_cancelable", lambda *_a, **_kw: None)

        with session_ctx.use_session(ctx), billing.use_ledger(ledger, cfg):
            with pytest.raises(BudgetExceeded):
                client.chat([{"role": "user", "content": "hello"}], max_tokens=500, stream=False)

        # Exactly 1 request hit the mock server; retry was refused by strict cap
        # because the ambiguous post-accept liability was retained, NEVER $0!
        assert req_count["n"] == 1
        snap = ledger.snapshot()
        assert snap["spent_usd"] == 0.0
        assert snap["ambiguous_liability_usd"] >= 0.014
        assert snap["reserved_usd"] == 0.0
        assert rb.reserved_usd >= 0.014

        receipt = ledger.export_receipt()
        amb_entries = [e for e in receipt["entries"] if e["status"] == "ambiguous_retained"]
        assert len(amb_entries) == 1
        assert amb_entries[0]["actual_usd"] is None
        assert amb_entries[0]["retained_liability_usd"] >= 0.014

        # Reconciling with provider's actual cost settles both ledger and RunBudget.
        with session_ctx.use_session(ctx), billing.use_ledger(ledger, cfg):
            rec_out = client.reconcile_reservation(
                amb_entries[0]["reservation_id"],
                actual_usd=0.002,
                reason="provider_invoice_settled",
            )
        assert rec_out["reconciled"] is True
        assert rec_out["outcome"] == "settled"
        receipt_after = ledger.export_receipt()
        assert receipt_after["totals"]["ambiguous_liability_usd"] == 0.0
        assert receipt_after["totals"]["metered_api_usd"] == 0.002
        assert rb.reserved_usd == 0.0
        assert abs(rb.spent_usd - 0.002) < 1e-9
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(2.0)


def test_cancellation_pre_send_vs_mid_stream_billing_receipt_and_requests(tmp_path):
    with LoopbackMultiProviderServer() as srv:
        cfg = _hosted_cfg(srv.openai_base_url, headroom_v2=True)
        ledger = billing.create_task_ledger(
            "wp9313-cancel", max_cost_usd=1.0, strict=True, workspace_root=tmp_path
        )
        rb = session_ctx.RunBudget(max_cost_usd=1.0)
        cancel_ev = threading.Event()
        cancel_ev.set()
        ctx = session_ctx.SessionContext(
            session_id="sess-cancel-pre", run_budget=rb, cancel_event=cancel_ev
        )
        client = LLMClient(cfg)
        client.echo_stream = False

        # 1. Pre-send cancellation -> 0 wire requests, $0 committed.
        with session_ctx.use_session(ctx), billing.use_ledger(ledger, cfg):
            with pytest.raises(RunCancelledError):
                client.chat(
                    [{"role": "user", "content": "hi"}],
                    max_tokens=200,
                    stream=False,
                    cancel_event=cancel_ev,
                )
        assert srv.requests_for("openai") == []
        assert ledger.export_receipt()["totals"]["attempts"] == 0
        assert rb.reserved_usd == 0.0

        # 2. Mid-stream cancellation -> 1 wire request, ambiguous liability retained.
        srv.enqueue({
            "provider": "openai",
            "text": "first chunk second chunk third chunk fourth chunk",
            "chunks": 6,
            "chunk_delay_s": 0.03,
        })
        mid_cancel = threading.Event()
        ctx_mid = session_ctx.SessionContext(
            session_id="sess-cancel-mid", run_budget=rb, cancel_event=mid_cancel
        )
        client2 = LLMClient(cfg)
        client2.echo_stream = False
        client2.stream_callback = lambda _delta: mid_cancel.set()

        with session_ctx.use_session(ctx_mid), billing.use_ledger(ledger, cfg):
            with pytest.raises(RunCancelledError):
                client2.chat(
                    [{"role": "user", "content": "stream this"}],
                    max_tokens=200,
                    stream=True,
                    cancel_event=mid_cancel,
                )

        assert len(srv.requests_for("openai")) == 1
        receipt = ledger.export_receipt()
        amb = [e for e in receipt["entries"] if e["status"] == "ambiguous_retained"]
        assert len(amb) == 1
        assert amb[0]["actual_usd"] is None
        assert amb[0]["retained_liability_usd"] > 0.0
        assert rb.reserved_usd > 0.0


# ===========================================================================
# 5. Flag-off (inference_headroom_v2=False) parity
# ===========================================================================

def test_flag_off_preserves_v092_headroom_and_retry_parity():
    cfg_off = Config()
    cfg_off.inference_headroom_v2 = False
    res = bound_context_by_headroom(16384, free_vram_mb=256.0, cfg=cfg_off)
    assert res == {"context_window": 16384, "clamped": False, "reason": "flag_off"}

    with LoopbackMultiProviderServer() as srv:
        cfg = _local_cfg(srv.openai_base_url, headroom_v2=False, context_tokens=16384)
        cfg._free_vram_mb = 256.0
        client = LLMClient(cfg)
        client.echo_stream = False
        # Context window is NOT clamped when inference_headroom_v2=False.
        assert client.context_tokens == 16384

        # HTTP 500 OOM is NOT retried when inference_headroom_v2=False (v0.9.2 parity).
        srv.enqueue(
            {"status": 500, "body": {"error": {"message": "CUDA out of memory"}}},
            {"text": "should never reach second response"},
        )
        with pytest.raises(LLMError) as exc:
            client.chat([{"role": "user", "content": "hi"}], max_tokens=256, stream=False)
        assert "500" in str(exc.value)
        assert len(srv.requests_for("openai")) == 1


# ===========================================================================
# 6. Gate N2 Blocker 4: Metered 500 _Transient, stale tool_calls, atomic lease
#    release, and no unauthorized hosted fallback on local exhaustion
# ===========================================================================

def test_metered_transient_500_retains_ambiguous_liability_and_429_releases_unbilled(
    tmp_path, monkeypatch
):
    with LoopbackMultiProviderServer() as srv:
        # 1. Hosted 500 -> _Transient(status_code=500) must retain ambiguous liability (never $0)
        srv.enqueue(
            {"status": 500, "body": {"error": {"message": "internal server error"}}},
            {"text": "would be retry if unbilled"},
        )
        cfg = _hosted_cfg(srv.openai_base_url, headroom_v2=True, price_in=10.0, price_out=30.0)
        ledger = billing.create_task_ledger(
            "wp9313-500-transient", max_cost_usd=0.02, strict=True, workspace_root=tmp_path
        )
        rb = session_ctx.RunBudget(max_cost_usd=0.02)
        ctx = session_ctx.SessionContext(session_id="sess-500-transient", run_budget=rb)
        client = LLMClient(cfg)
        client.echo_stream = False
        monkeypatch.setattr(client, "_sleep_cancelable", lambda *_a, **_kw: None)

        with session_ctx.use_session(ctx), billing.use_ledger(ledger, cfg):
            with pytest.raises(BudgetExceeded):
                client.chat([{"role": "user", "content": "hello"}], max_tokens=500, stream=False)

        assert len(srv.requests_for("openai")) == 1
        snap = ledger.snapshot()
        assert snap["ambiguous_liability_usd"] >= 0.014
        assert rb.reserved_usd >= 0.014
        receipt = ledger.export_receipt()
        amb = [e for e in receipt["entries"] if e["status"] == "ambiguous_retained"]
        assert len(amb) == 1
        assert amb[0]["actual_usd"] is None
        assert amb[0]["retained_liability_usd"] >= 0.014

        # 2. Clean 429 _Transient IS unbilled and retries cleanly within the same tight cap
    with LoopbackMultiProviderServer() as srv429:
        cfg429 = _hosted_cfg(srv429.openai_base_url, headroom_v2=True, price_in=10.0, price_out=30.0)
        srv429.enqueue(
            {"status": 429, "body": {"error": {"message": "rate limit"}}},
            {"text": "ok-after-429"},
        )
        ledger429 = billing.create_task_ledger(
            "wp9313-429-transient", max_cost_usd=0.02, strict=True, workspace_root=tmp_path
        )
        rb429 = session_ctx.RunBudget(max_cost_usd=0.02)
        ctx429 = session_ctx.SessionContext(session_id="sess-429-transient", run_budget=rb429)
        client429 = LLMClient(cfg429)
        client429.echo_stream = False
        monkeypatch.setattr(client429, "_sleep_cancelable", lambda *_a, **_kw: None)
        with session_ctx.use_session(ctx429), billing.use_ledger(ledger429, cfg429):
            out = client429.chat([{"role": "user", "content": "hello"}], max_tokens=500, stream=False)
        assert out == "ok-after-429"
        assert ledger429.snapshot()["ambiguous_liability_usd"] == 0.0


def test_stale_tool_calls_from_chat_turn_do_not_block_subsequent_chat_retry():
    with LoopbackMultiProviderServer() as srv:
        cfg = _local_cfg(srv.openai_base_url, headroom_v2=True)
        client = LLMClient(cfg)
        client.echo_stream = False
        # Simulate a prior chat_turn() leaving last_tool_calls populated.
        client.last_tool_calls = [{"id": "tc_prev", "name": "read", "arguments_json": "{}"}]

        srv.enqueue({"text": "clean-chat-after-tool-turn"})
        out = client.chat([{"role": "user", "content": "hi"}], max_tokens=128, stream=False)
        assert out == "clean-chat-after-tool-turn"
        assert client.last_tool_calls == []

        # Also verify _execute_with_retry resets last_tool_calls per attempt so a
        # retryable error after a previous chat_turn still retries cleanly.
        client.last_tool_calls = [{"id": "tc_stale", "name": "read", "arguments_json": "{}"}]
        attempts = {"n": 0}

        def flaky_then_ok(*_a, **_kw):
            attempts["n"] += 1
            if attempts["n"] == 1:
                err = LLMError("0-token disconnect")
                err.retryable = True
                raise err
            return "recovered"

        assert client._execute_with_retry(flaky_then_ok, [{"role": "user", "content": "hi"}], 64) == "recovered"
        assert attempts["n"] == 2


def test_exhausted_local_oom_and_restart_retries_never_fallback_to_hosted(tmp_path):
    with LoopbackMultiProviderServer() as local_srv, LoopbackMultiProviderServer() as hosted_srv:
        # Enqueue OOM failures exceeding max_headroom_retries (1 initial + 2 retries = 3)
        for _ in range(4):
            local_srv.enqueue(
                {"status": 500, "body": {"error": {"message": "CUDA out of memory"}}}
            )
        hosted_srv.enqueue({"text": "UNAUTHORIZED HOSTED FALLBACK"})

        cfg = _local_cfg(local_srv.openai_base_url, headroom_v2=True, context_tokens=16384)
        cfg._free_vram_mb = 2048.0
        # Attach hosted fallback fields to ensure local exhaustion never escalates/falls back
        cfg.fallback_base_url = hosted_srv.openai_base_url
        cfg.hosted_base_url = hosted_srv.openai_base_url
        cfg.escalate_model = "gpt-4o"

        ledger = billing.create_task_ledger(
            "wp9313-local-exhaust", max_cost_usd=1.0, strict=True, workspace_root=tmp_path
        )
        client = LLMClient(cfg)
        client.echo_stream = False

        with billing.use_ledger(ledger, cfg):
            with pytest.raises(LLMError, match="out of memory|500"):
                client.chat([{"role": "user", "content": "hi"}], max_tokens=4096, stream=False)

        assert len(local_srv.requests_for("openai")) == 3
        assert hosted_srv.requests_for("openai") == []
        assert ledger.snapshot()["spent_usd"] == 0.0


def test_reconcile_lease_ownership_atomic_released_under_concurrency():
    mgr = ModelLeaseManager()
    h = mgr.acquire("s1", LOCAL, "model-a", timeout_s=5.0)
    mgr._leases[h.lease_id].lost = True

    barrier = threading.Barrier(4)
    results: list[dict] = []
    lock = threading.Lock()

    def worker():
        barrier.wait(timeout=5.0)
        res = reconcile_lease_ownership(mgr, h, reason="concurrent_lost")
        with lock:
            results.append(res)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)

    released_count = sum(1 for r in results if r["released"] is True)
    already_count = sum(1 for r in results if r["already_released"] is True)
    assert released_count == 1
    assert already_count == 3
