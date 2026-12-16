"""Regression coverage for warm-server post-cancel recovery (RP-02).

* Warm ``RpcServer``: a cancelled ask must not leave the shared client's
  internal ``_cancel`` flag latched and abort the next ask.
* Warm ``AcpServer``: a cancelled prompt must not wedge later prompts, while a
  cancel addressed to an idle sibling session must leave the active one alive.
* TUI ``_refresh_warmup``: an abandoned Turn-1 worker raising ``CancelledError``
  after Turn 2 starts must never print a stale model warning onto Turn 2.
"""
from __future__ import annotations

import io
import json
import queue
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from pedacito import acp, llm, rpc, security  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.llm.client import LLMClient  # noqa: E402
from pedacito.tui import TuiSession  # noqa: E402
from test_sprint5_rpc import Harness  # noqa: E402


@pytest.fixture(autouse=True)
def _no_lingering_hook():
    yield
    security.install_permission_hook(None)


class _LatchClient:
    """Mirrors the LLMClient cancel/reset latch used by RPC/ACP."""

    def __init__(self):
        self._cancel = threading.Event()
        self.cancel_event = None

    def cancel(self):
        self._cancel.set()

    def reset_cancel(self):
        self._cancel.clear()

    def check_cancel(self):
        if self._cancel.is_set():
            raise llm.RunCancelledError(
                "Stopped by user during the rate-limit wait.")


# ---------------------------------------------------------------------------
# LLMClient.reset_cancel
# ---------------------------------------------------------------------------
def test_llm_client_reset_cancel_clears_only_internal_flag():
    client = object.__new__(LLMClient)
    client.cfg = SimpleNamespace()
    client._cancel = threading.Event()
    caller_token = threading.Event()
    client.cancel_event = caller_token

    client._cancel.set()
    with pytest.raises(llm.RunCancelledError):
        client._await_shared_cooldown()

    client.reset_cancel()
    assert not client._cancel.is_set()
    assert caller_token.is_set() is False

    # A caller-owned cancellation token is preserved by reset_cancel and the
    # cooldown pre-check still aborts immediately.
    caller_token.set()
    with pytest.raises(llm.RunCancelledError):
        client._await_shared_cooldown()


# ---------------------------------------------------------------------------
# Warm RpcServer post-cancel recovery
# ---------------------------------------------------------------------------
def test_warm_rpc_post_cancel_ask_executes_normally():
    client = _LatchClient()
    started = threading.Event()
    release = threading.Event()

    def run(h, task, apply, refine, plan, r):
        client.check_cancel()
        if task == "slow":
            started.set()
            assert release.wait(5)
            return r
        r.reply = f"done:{task}"
        return r

    h = Harness(run=run)
    h.server.set_client(client)
    try:
        h.inp.feed({"id": 1, "method": "ask",
                    "params": {"task": "slow", "events": False}})
        assert started.wait(5)
        h.inp.feed({"id": 2, "method": "cancel"})
        assert h.respond(2)["ok"]
        assert client._cancel.is_set()
        release.set()
        first = h.respond(1)
        assert not first["ok"] and first["error"] == "cancelled"

        h.inp.feed({"id": 3, "method": "ask",
                    "params": {"task": "next", "events": False}})
        second = h.respond(3, timeout=10)
        assert second["ok"], second
        assert second["result"]["reply"] == "done:next"
        assert not client._cancel.is_set()
    finally:
        h.stop()


# ---------------------------------------------------------------------------
# Warm AcpServer post-cancel recovery + sibling cancel isolation
# ---------------------------------------------------------------------------
class _AcpLineIn:
    def __init__(self):
        self.q: "queue.Queue[str]" = queue.Queue()

    def feed(self, obj) -> None:
        self.q.put(json.dumps(obj) + "\n")

    def close(self) -> None:
        self.q.put("")

    def readline(self) -> str:
        return self.q.get()


class _AcpLineOut:
    def __init__(self):
        self._frames: list[dict] = []
        self._lock = threading.Lock()

    def write(self, s: str) -> None:
        with self._lock:
            for line in s.splitlines():
                if line.strip():
                    self._frames.append(json.loads(line))

    def flush(self) -> None:
        pass

    def close(self) -> None:
        pass

    def frames(self) -> list[dict]:
        with self._lock:
            return list(self._frames)


class _FakeRes:
    reply = "all done"
    applied = False
    results: list = []
    steps = ["read a.py"]
    tests_ok = None
    ok = True
    stats = {"calls": 1, "prompt_tokens": 10, "completion_tokens": 5,
             "cost": 0.0, "seconds": 0.1, "session": "s-1"}


class _AcpHarness:
    def __init__(self, tmp_path: Path, run):
        self.root = Path(tmp_path).resolve()
        self.inp = _AcpLineIn()
        self.out = _AcpLineOut()
        self.seen_tasks: list[str] = []

        def _run(task, apply=False, refine=False, plan=None):
            self.seen_tasks.append(task)
            return run(self, task, apply, refine, plan)

        self.server = rpc.RpcServer(
            run=_run, explain=lambda q: f"about {q}",
            status=lambda: {"model": "fake"}, switch=lambda r, k: r,
            permission_timeout=5.0)
        self.bridge = acp.AcpServer(
            self.server, project_root=self.root, input_stream=self.inp,
            output_stream=self.out,
            set_profile=lambda ref: None,
            set_execution_mode=lambda mode: None,
            on_images=lambda images: None,
            get_last_result=lambda: None)
        self.thread = threading.Thread(target=self.bridge.serve, daemon=True)
        self.thread.start()
        deadline = time.time() + 5
        while time.time() < deadline:
            if security.permission_handler() is not None:
                return
            time.sleep(0.01)
        raise AssertionError("ACP permission hook was never installed")

    def send(self, method, params=None, *, id=None):
        msg = {"jsonrpc": "2.0", "method": method}
        if id is not None:
            msg["id"] = id
        if params is not None:
            msg["params"] = params
        self.inp.feed(msg)
        return id

    def wait(self, pred, what, timeout=6.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            got = [f for f in self.out.frames() if pred(f)]
            if got:
                return got[-1]
            time.sleep(0.02)
        raise AssertionError(f"no frame for {what}; saw {self.out.frames()}")

    def response(self, req_id, timeout=6.0):
        return self.wait(
            lambda f: f.get("id") == req_id
            and ("result" in f or "error" in f),
            f"response to {req_id}", timeout)

    def new_session(self, req_id):
        self.send("session/new", {"cwd": str(self.root)}, id=req_id)
        res = self.response(req_id)
        assert "result" in res, res
        return res["result"]["sessionId"]

    def stop(self):
        self.inp.close()
        self.thread.join(timeout=5)
        assert not self.thread.is_alive(), "ACP serve() did not exit at EOF"


def test_warm_acp_post_cancel_prompt_executes_normally(tmp_path):
    client = _LatchClient()
    started = threading.Event()
    release = threading.Event()

    def run(b, task, apply, refine, plan):
        client.check_cancel()
        if task == "slow":
            started.set()
            assert release.wait(5)
            return _FakeRes()
        res = _FakeRes()
        res.reply = f"done:{task}"
        return res

    b = _AcpHarness(tmp_path, run)
    b.server.set_client(client)
    try:
        sid = b.new_session("new-a")
        b.send("session/prompt", {
            "sessionId": sid,
            "prompt": [{"type": "text", "text": "slow"}],
        }, id=10)
        assert started.wait(5)
        b.send("session/cancel", {"sessionId": sid}, id=11)
        assert b.response(11)["result"]["cancelled"] is True
        release.set()
        cancelled = b.response(10, timeout=10)
        assert cancelled["result"]["stopReason"] == "cancelled", cancelled

        b.send("session/prompt", {
            "sessionId": sid,
            "prompt": [{"type": "text", "text": "after"}],
        }, id=12)
        after = b.response(12, timeout=10)
        assert after["result"]["stopReason"] == "end_turn", after
        assert b.seen_tasks[-1] == "after"
        assert not client._cancel.is_set()
    finally:
        b.stop()


def test_acp_cancel_for_inactive_sibling_leaves_active_prompt_alive(tmp_path):
    client = _LatchClient()
    started = threading.Event()
    release = threading.Event()

    def run(b, task, apply, refine, plan):
        client.check_cancel()
        started.set()
        assert release.wait(5)
        res = _FakeRes()
        res.reply = f"done:{task}"
        return res

    b = _AcpHarness(tmp_path, run)
    b.server.set_client(client)
    try:
        sid_a = b.new_session("new-a")
        sid_b = b.new_session("new-b")
        b.send("session/prompt", {
            "sessionId": sid_a,
            "prompt": [{"type": "text", "text": "active-a"}],
        }, id=20)
        assert started.wait(5)

        # Cancelling idle sibling B must not touch A's in-flight prompt.
        b.send("session/cancel", {"sessionId": sid_b}, id=21)
        sibling = b.response(21)
        assert sibling["result"]["cancelled"] is False, sibling
        assert not client._cancel.is_set()
        assert not release.is_set()

        release.set()
        res = b.response(20, timeout=10)
        assert res["result"]["stopReason"] == "end_turn", res
        assert b.seen_tasks == ["active-a"]
    finally:
        b.stop()


# ---------------------------------------------------------------------------
# TUI detached Turn-1 warmup cancellation must not leak onto Turn 2
# ---------------------------------------------------------------------------
def _start_worker_turn(session, work):
    """Mirror the runtime/wiring of ``_run_in_worker`` for one turn."""
    session._install_run_runtime()
    run_cancel = session._cancel_event
    holder = {"result": None, "error": None, "telemetry": {},
              "done": False, "cancelled": False}

    def runner():
        worker_tid = threading.get_ident()
        if run_cancel is not None:
            session._worker_cancel_events[worker_tid] = run_cancel
        try:
            with session._run_session_context():
                holder["result"] = work()
        except BaseException as exc:          # noqa: BLE001
            holder["error"] = exc
        finally:
            try:
                if session._worker_cancel_events.get(worker_tid) is run_cancel:
                    session._worker_cancel_events.pop(worker_tid, None)
            except Exception:
                pass
            holder["done"] = True

    thread = threading.Thread(target=runner, daemon=True)
    session._task_thread = thread
    session._task_holder = holder
    session._task_running = True
    thread.start()
    return thread, holder


def test_tui_detached_warmup_cancel_does_not_warn_on_turn2(tmp_path):
    class WarmupClient:
        def __init__(self):
            self.cancel_event = None
            self._cancel = threading.Event()
            self.stats = {}
            self.context_tokens = 32768

        def set_cancel_event(self, event):
            self.cancel_event = event

        def cancel(self):
            self._cancel.set()

        def reset_cancel(self):
            self._cancel.clear()

        def check(self, warn=False):
            if threading.get_ident() == turn1_tid["tid"]:
                raise llm.CancelledError(
                    "model check cancelled (Stop pressed)")
            return ""

        def warmup(self):
            return None

    client = WarmupClient()
    session = TuiSession(tmp_path, Config(check_for_updates=False),
                         client=client, headless=True,
                         stdin=io.StringIO(""), stdout=io.StringIO())
    turn1_blocked = threading.Event()
    release_turn1 = threading.Event()
    turn1_tid: dict[str, int | None] = {"tid": None}
    turn2_warmed = threading.Event()
    finish_turn2 = threading.Event()

    def work1():
        turn1_tid["tid"] = threading.get_ident()
        turn1_blocked.set()
        # Simulate a slow warmup HTTP probe blocking past the 0.75s abandon
        # grace before Turn 1 re-enters the warmup helper.
        assert release_turn1.wait(5)
        session._refresh_warmup(client)
        return "turn1"

    def work2():
        session._refresh_warmup(client)
        turn2_warmed.set()
        assert finish_turn2.wait(5)
        return "turn2-ok"

    t1 = t2 = None
    try:
        t1, holder1 = _start_worker_turn(session, work1)
        assert turn1_blocked.wait(5)
        tid1 = turn1_tid["tid"]
        # Ctrl-C, then abandon after the 0.75s grace while Turn 1 is blocked.
        session._cancel_task()
        time.sleep(0.8)
        session._abandon_cancelled_task(t1)
        assert session._cancel_event is None
        # A still-running detached worker keeps its own cancel token entry.
        assert tid1 in session._worker_cancel_events

        t2, holder2 = _start_worker_turn(session, work2)
        assert turn2_warmed.wait(5)
        # Detached Turn 1 raises CancelledError after Turn 2 has started.
        release_turn1.set()
        t1.join(timeout=5)
        assert not t1.is_alive()
        finish_turn2.set()
        t2.join(timeout=5)
        assert not t2.is_alive()

        assert holder2.get("error") is None, holder2
        assert holder2.get("result") == "turn2-ok"
        text = "\n".join(body for _kind, body in session.transcript)
        assert "model warning" not in text
        assert "model check cancelled" not in text
        # Turn 2's finalizer clears its own cancel token.
        session._finish_task(holder2)
        assert session._cancel_event is None
    finally:
        release_turn1.set()
        finish_turn2.set()
        for thread in (t1, t2):
            if thread is not None:
                thread.join(timeout=5)
        session.close()
