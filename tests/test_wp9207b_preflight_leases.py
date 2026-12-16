"""WP-9207-B: Universal Context-Budget Preflight (W057) & Suspend-Safe GPU Leases (W060).

Real-boundary regression tests using LoopbackMultiProviderServer and real
multiprocessing processes (no mocked LLMClient internals).
"""

from __future__ import annotations

import hashlib
import json
import multiprocessing
import os
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import index as index_mod  # noqa: E402
from pedacito import interleaved  # noqa: E402
from pedacito import leases  # noqa: E402
from pedacito.agent import Agent  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.leases import (  # noqa: E402
    CrossProcessDeviceLease,
    LeaseLostError,
    ModelLeaseManager,
)
from pedacito.llm import LLMClient, LLMError  # noqa: E402
from pedacito.loop.phases import execute_step  # noqa: E402
from tests.helpers.v092_harnesses import (  # noqa: E402
    TINY_PNG_B64,
    LoopbackMultiProviderServer,
)


def _tiny_project(tmp_path: Path, files: dict[str, str] | None = None):
    root = tmp_path / "proj"
    root.mkdir(parents=True, exist_ok=True)
    for rel, content in (files or {
        "app.py": "def greet(name: str) -> str:\n    return f'hi {name}'\n",
    }).items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    cfg = Config()
    cfg.log_events = False
    cfg.log_sessions = False
    cfg.use_memory = False
    cfg.use_skills = False
    cfg.allow_mcp = False
    cfg.git_context = False
    cfg.post_edit_check = False
    cfg.verify_answer = "off"
    cfg.sources = {}
    idx = index_mod.build([str(root)], cfg, client=None, summarise=False,
                          root=root, verbose=False)
    return root, idx, cfg


def _configure_4k(cfg: Config, base_url: str, *, hosted: bool = False,
                  creative: bool = False) -> Config:
    cfg.base_url = base_url
    cfg.model = "tiny-4k-model"
    cfg.context_tokens = 4096
    cfg.reserve_tokens = 1024
    cfg.max_tokens_step = 400
    cfg.max_tokens_answer = 512
    cfg.request_max_tokens_cap = 32768
    cfg.flat_map_token_budget = 300
    cfg.creative_mode = creative
    if hosted:
        cfg.active_tier = "hosted"
        cfg.api_key = "sk-wp9207b-test"
    else:
        cfg.active_tier = "tiny"
        cfg.api_key = ""
    return cfg


def _prefix_sha(messages: list[dict]) -> str:
    canon = json.dumps(messages[:2], sort_keys=True, separators=(",", ":"),
                       ensure_ascii=True)
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()


# ===========================================================================
# Part A: W057 — Universal Context-Budget Preflight (Real Loopback Server)
# ===========================================================================

@pytest.mark.parametrize("hosted", [False, True])
def test_w057_gather_refuses_oversized_task_pins_images_with_zero_wire_calls(
        tmp_path: Path, hosted: bool):
    """Gather must refuse oversized task, oversized @pin, and oversized images
    on a 4096-token profile (both local and hosted) with ZERO wire calls."""
    big_pin_text = "x = 1  # pinned line\n" * 650  # ~12k chars (~3.3k tokens)
    root, idx, cfg = _tiny_project(tmp_path, {
        "app.py": "def add(a, b):\n    return a + b\n",
        "notes/big_pin.txt": big_pin_text,
    })
    huge_task = "Analyze every requirement carefully:\n" + ("detail word " * 2500)
    images = [{"mime": "image/png", "data": TINY_PNG_B64} for _ in range(4)]

    with LoopbackMultiProviderServer() as srv:
        _configure_4k(cfg, srv.openai_base_url, hosted=hosted)
        client = LLMClient(cfg)
        agent = Agent(idx, client, cfg)

        # 1. Oversized task
        with pytest.raises(LLMError) as exc1:
            agent.gather(huge_task, verbose=False)
        assert "Reduce ONE OR MORE" in str(exc1.value)
        assert "4,096" in str(exc1.value)
        assert srv.requests_for("openai") == []

        # 2. Oversized @pin
        with pytest.raises(LLMError) as exc2:
            agent.gather("Summarize @notes/big_pin.txt carefully", verbose=False)
        assert "Reduce ONE OR MORE" in str(exc2.value)
        assert srv.requests_for("openai") == []

        # 3. Oversized image attachments (4 * 1000 = 4000 tokens)
        with pytest.raises(LLMError) as exc3:
            agent.gather("Describe these images", verbose=False, images=images)
        assert "Reduce ONE OR MORE" in str(exc3.value)
        assert "attached images" in str(exc3.value)
        assert srv.requests_for("openai") == []


@pytest.mark.parametrize("hosted", [False, True])
def test_w057_planning_phases_refuse_oversized_with_zero_wire_calls(
        tmp_path: Path, hosted: bool):
    """Edit-intent planning and hybrid architect planning refuse oversized
    prompts on 4096-token windows before dispatching any wire call."""
    root, idx, cfg = _tiny_project(tmp_path)
    huge_task = "Refactor module:\n" + ("clause " * 2500)

    with LoopbackMultiProviderServer() as srv:
        _configure_4k(cfg, srv.openai_base_url, hosted=hosted)
        client = LLMClient(cfg)
        agent = Agent(idx, client, cfg)

        # 1. plan_edit_intents
        with pytest.raises(LLMError) as exc:
            agent.plan_edit_intents(huge_task, "src")
        assert "Reduce ONE OR MORE" in str(exc.value)
        assert srv.requests_for("openai") == []

        # 2. hybrid architect stage1 + gather preflight in execute_step.run_task
        cfg.execution_mode = "two_phase"
        cfg.hybrid_routing = True
        cfg.architect_model = "arch-4k"
        cfg.architect_provider = ""
        with pytest.raises(LLMError) as exc2:
            execute_step.run_task(root, cfg, client, agent, idx, huge_task,
                                  apply=False, review=False)
        assert "Reduce ONE OR MORE" in str(exc2.value)
        assert srv.requests_for("openai") == []

        # 3. interleaved execution_mode via execute_step.run_task
        cfg.execution_mode = "interleaved"
        tr = execute_step.run_task(root, cfg, client, agent, idx, huge_task,
                                   apply=False, review=False)
        assert tr.ok is False
        assert "Reduce ONE OR MORE" in tr.reply
        assert srv.requests_for("openai") == []


@pytest.mark.parametrize("hosted", [False, True])
def test_w057_answer_and_creative_bypass_removed_and_max_tokens_clamped(
        tmp_path: Path, hosted: bool):
    """Creative mode never bypasses limit <= 0, never requests max_tokens=8192 on
    a 4096-token window, and hosted tiny context_tokens=4096 is enforced."""
    root, idx, cfg = _tiny_project(tmp_path)
    huge_task = "Build a neon dashboard:\n" + ("section " * 2500)
    images = [{"mime": "image/png", "data": TINY_PNG_B64} for _ in range(4)]

    with LoopbackMultiProviderServer() as srv:
        _configure_4k(cfg, srv.openai_base_url, hosted=hosted, creative=True)
        client = LLMClient(cfg)
        agent = Agent(idx, client, cfg)

        # 1. Creative + oversized task -> refused with 0 wire calls
        with pytest.raises(LLMError) as exc1:
            agent.answer(huge_task, "src", stream=False)
        assert "Reduce ONE OR MORE" in str(exc1.value)
        assert srv.requests_for("openai") == []

        # 2. Creative + 4 images -> refused with 0 wire calls (bypass removed)
        with pytest.raises(LLMError) as exc2:
            agent.answer("Describe UI", "src", stream=False, images=images)
        assert "Reduce ONE OR MORE" in str(exc2.value)
        assert srv.requests_for("openai") == []

        # 3. Structured answer oversized -> refused with 0 wire calls
        cfg.edit_mode = "structured"
        with pytest.raises(LLMError):
            agent.answer(huge_task, "src", stream=False)
        assert srv.requests_for("openai") == []
        cfg.edit_mode = "legacy"

        # 4. In-budget creative prompt on 4096 window -> max_tokens clamped < 4096
        srv.enqueue({"text": "No changes needed."})
        reply = agent.answer("Redesign the hero section", "src", stream=False)
        assert "No changes" in reply
        reqs = srv.requests_for("openai")
        assert len(reqs) == 1
        sent_max = reqs[0]["body"]["max_tokens"]
        assert 256 <= sent_max < 4096, f"expected clamped max_tokens < 4096, got {sent_max}"
        assert sent_max != 8192


@pytest.mark.parametrize("hosted", [False, True])
def test_w057_interleaved_refuses_oversized_and_clamps_in_budget(
        tmp_path: Path, hosted: bool):
    """Interleaved loop refuses oversized tasks/images with 0 wire calls and
    clamps max_tokens to available headroom on 4096-token windows."""
    root, idx, cfg = _tiny_project(tmp_path)
    huge_task = "Update app.py:\n" + ("requirement " * 2500)
    images = [{"mime": "image/png", "data": TINY_PNG_B64} for _ in range(4)]

    with LoopbackMultiProviderServer() as srv:
        _configure_4k(cfg, srv.openai_base_url, hosted=hosted)
        cfg.tool_mode = "json"
        cfg.max_tokens_answer = 8192
        client = LLMClient(cfg)
        agent = Agent(idx, client, cfg)

        # 1. Oversized task -> STOP_ERROR, 0 wire calls
        res1 = interleaved.run_interleaved(agent, huge_task, apply=False)
        assert res1.ok is False
        assert res1.stop_reason == interleaved.STOP_ERROR
        assert "Reduce ONE OR MORE" in res1.error
        assert srv.requests_for("openai") == []

        # 2. Oversized images -> STOP_ERROR, 0 wire calls
        cfg._task_images = images
        try:
            res2 = interleaved.run_interleaved(agent, "Inspect images", apply=False)
        finally:
            cfg._task_images = []
        assert res2.ok is False
        assert res2.stop_reason == interleaved.STOP_ERROR
        assert "attached images" in res2.error
        assert srv.requests_for("openai") == []

        # 3. In-budget turn -> succeeds, max_tokens strictly clamped < 4096
        srv.enqueue({
            "text": json.dumps({
                "tool": "finish",
                "arguments": {"summary": "Checked app.py."},
            }),
        })
        res3 = interleaved.run_interleaved(agent, "Check app.py", apply=False)
        assert res3.ok is True
        reqs = srv.requests_for("openai")
        assert len(reqs) == 1
        sent_max = reqs[0]["body"]["max_tokens"]
        assert 256 <= sent_max < 4096


def test_w057_in_budget_turns_preserve_byte_identical_kv_prefixes(tmp_path: Path):
    """In-budget gather and interleaved turns must never mutate system/user0
    prefixes across consecutive turns."""
    root, idx, cfg = _tiny_project(tmp_path)

    with LoopbackMultiProviderServer() as srv:
        _configure_4k(cfg, srv.openai_base_url, hosted=False)
        cfg.tool_mode = "json"
        cfg.max_tokens_answer = 512
        client = LLMClient(cfg)
        agent = Agent(idx, client, cfg)

        # Two-turn interleaved run: turn 1 reads app.py, turn 2 finishes.
        srv.enqueue(
            {"text": json.dumps({
                "tool": "read",
                "arguments": {"file": "app.py", "start": 1, "end": 5},
            })},
            {"text": json.dumps({
                "tool": "finish",
                "arguments": {"summary": "Done."},
            })},
        )
        res = interleaved.run_interleaved(agent, "Read app.py", apply=False)
        assert res.ok is True
        reqs = srv.requests_for("openai")
        assert len(reqs) == 2
        m1 = reqs[0]["body"]["messages"]
        m2 = reqs[1]["body"]["messages"]
        assert m1[:2] == m2[:2]
        assert _prefix_sha(m1) == _prefix_sha(m2)

        # Two-turn gather run: turn 1 reads app.py, turn 2 says done.
        srv.clear_requests()
        cfg.tool_mode = "grammar"
        srv.enqueue(
            {"text": json.dumps({
                "action": "read",
                "file": "app.py",
                "start": 1,
                "end": 5,
                "reasoning": "inspect",
            })},
            {"text": json.dumps({
                "action": "done",
                "reasoning": "enough",
            })},
        )
        agent.gather("Read app.py", verbose=False)
        greqs = srv.requests_for("openai")
        assert len(greqs) == 2
        gm1 = greqs[0]["body"]["messages"]
        gm2 = greqs[1]["body"]["messages"]
        assert gm1[:2] == gm2[:2]
        assert _prefix_sha(gm1) == _prefix_sha(gm2)


# ===========================================================================
# Part B: W060 — Suspend/Resume-Safe GPU Leases & Monotonic Load Deadlines
# ===========================================================================

def _lease_holder_worker(lease_dir: str, pool_key: str, ready_q, release_q):
    d = CrossProcessDeviceLease(lease_dir, heartbeat_ttl_s=0.2)
    tok = d.acquire(pool_key, session_id="live-proc",
                    server_url="http://127.0.0.1:11434",
                    model_id="qwen-4b", timeout_s=10.0)
    # Stop heartbeat to simulate process freeze across host S3 suspend.
    d._stop_heartbeat(tok)
    ready_q.put(tok)
    release_q.get(timeout=15)
    d.release(tok)


def _lease_crash_worker(lease_dir: str, pool_key: str, tok_file: str):
    d = CrossProcessDeviceLease(lease_dir, heartbeat_ttl_s=0.2)
    tok = d.acquire(pool_key, session_id="crash-proc",
                    server_url="http://127.0.0.1:11434",
                    model_id="qwen-4b", timeout_s=10.0)
    Path(tok_file).write_text(tok, encoding="utf-8")
    os._exit(0)


def test_w060_live_pid_lease_never_stolen_on_wall_clock_jump(tmp_path: Path,
                                                             monkeypatch):
    """A live owner PID must NEVER lose its GPU lease solely because wall-clock
    heartbeat TTL elapsed across host suspend/resume; dead PID IS reclaimed."""
    lease_dir = str(tmp_path)
    ready_q: multiprocessing.Queue = multiprocessing.Queue()
    release_q: multiprocessing.Queue = multiprocessing.Queue()
    proc = multiprocessing.Process(
        target=_lease_holder_worker,
        args=(lease_dir, "gpu-pool", ready_q, release_q),
        daemon=True,
    )
    try:
        proc.start()
        tok_a = ready_q.get(timeout=15)

        # Simulate a +1 hour wall-clock jump past heartbeat_ttl_s=0.2.
        real_time = time.time
        monkeypatch.setattr(leases.time, "time", lambda: real_time() + 3600.0)

        d2 = CrossProcessDeviceLease(lease_dir, heartbeat_ttl_s=0.2)
        holder = d2.current_holder("gpu-pool")
        assert holder is not None
        assert holder["token"] == tok_a
        assert holder["stale"] is False

        with pytest.raises(TimeoutError):
            d2.acquire("gpu-pool", session_id="intruder",
                       server_url="http://127.0.0.1:11434",
                       model_id="other-model", timeout_s=0.25)

        # Owner still holds the exact same token.
        assert d2.current_holder("gpu-pool")["token"] == tok_a

        release_q.put("go")
        proc.join(timeout=10)
        assert not proc.is_alive()
    finally:
        if proc.is_alive():
            proc.kill()
            proc.join(timeout=2)

    # Dead PID IS reclaimed immediately.
    tok_file = tmp_path / "dead-tok"
    cproc = multiprocessing.Process(
        target=_lease_crash_worker,
        args=(lease_dir, "gpu-pool", str(tok_file)),
        daemon=True,
    )
    try:
        cproc.start()
        cproc.join(timeout=15)
        assert not cproc.is_alive()
    finally:
        if cproc.is_alive():
            cproc.kill()
            cproc.join(timeout=2)

    d3 = CrossProcessDeviceLease(lease_dir, heartbeat_ttl_s=30.0)
    tok_b = d3.acquire("gpu-pool", session_id="reclaimer",
                       server_url="http://127.0.0.1:11434",
                       model_id="qwen-4b", timeout_s=5.0)
    assert tok_b != tok_file.read_text(encoding="utf-8")
    assert d3.release(tok_b) is True


def test_w060_pid_reuse_detected_via_process_start_time(tmp_path: Path,
                                                         monkeypatch):
    """If a dead PID was reused by a different process (started_at mismatch),
    _stale returns True and reclaims the record."""
    d = CrossProcessDeviceLease(tmp_path, heartbeat_ttl_s=30.0)
    rec = {
        "token": "x:1:deadbeef",
        "pid": os.getpid() + 100000,
        "started_at": 100.0,
    }
    monkeypatch.setattr(leases, "_pid_alive", lambda _pid: True)
    monkeypatch.setattr(leases, "_process_start_time", lambda _pid: 500.0)
    assert d._stale(rec) is True


def test_w060_explicit_token_loss_raises_lease_lost_error_and_aborts_client(
        tmp_path: Path):
    """Token loss notifies owner cancel_event, raises LeaseLostError on
    verify(), and aborts LLMClient before sending an unleased request."""
    lease_dir = tmp_path / "leases"
    leases.reset_default_lease_manager()
    mgr = ModelLeaseManager(cross_process=True, lease_dir=lease_dir)
    leases._default_manager = mgr
    try:
        with LoopbackMultiProviderServer() as srv:
            cancel_ev = threading.Event()
            handle = mgr.acquire(
                "owner-sess", srv.openai_base_url, "qwen-4b",
                timeout_s=5.0, cancel_event=cancel_ev,
            )
            assert handle.lost is False
            handle.verify()

            # Externally revoke the underlying cross-process lease on disk.
            pool_key = mgr._pool_key(srv.openai_base_url, None)
            assert mgr._device_lease.revoke(pool_key) is True

            assert handle.lost is True
            assert cancel_ev.is_set() is True
            with pytest.raises(LeaseLostError):
                handle.verify()

            # LLMClient refuses to send unleased requests and propagates LeaseLostError.
            cfg = Config()
            cfg.base_url = srv.openai_base_url
            cfg.model = "qwen-4b"
            cfg.active_tier = "tiny"
            client = LLMClient(cfg)
            with pytest.raises(LeaseLostError):
                client.chat([{"role": "user", "content": "hello"}],
                            max_tokens=64, stream=False)
            assert srv.requests_for("openai") == []
            handle.release()
    finally:
        leases.reset_default_lease_manager()


def test_w060_load_wait_survives_wall_clock_and_suspend_jumps(
        tmp_path: Path, monkeypatch):
    """Simulated wall-clock jump AND suspend-clock jump during LLMClient model
    load wait must NOT prematurely expire; real active timeout still fires."""
    with LoopbackMultiProviderServer() as srv:
        cfg = Config()
        cfg.base_url = srv.openai_base_url
        cfg.model = "qwen-4b"
        cfg.active_tier = "tiny"
        cfg.load_wait_seconds = 10.0

        fake_clock = {"wall": 1_700_000_000.0, "mono": 1000.0}
        monkeypatch.setattr("pedacito.llm.client.time.time",
                            lambda: fake_clock["wall"])
        monkeypatch.setattr("pedacito.llm.client.time.monotonic",
                            lambda: fake_clock["mono"])

        # Case 1: +3600s wall-clock jump AND +600s suspend monotonic jump on sleep
        srv.enqueue(
            {"status": 503, "body": {"error": {"message": "model is loading"}}},
            {"status": 503, "body": {"error": {"message": "model is loading"}}},
            {"text": "Loaded after suspend!"},
        )
        client = LLMClient(cfg)

        def fake_sleep_suspend(seconds, cancel_event=None):
            del seconds, cancel_event
            fake_clock["wall"] += 3600.0
            fake_clock["mono"] += 600.0

        monkeypatch.setattr(client, "_sleep_cancelable", fake_sleep_suspend)
        out = client.chat([{"role": "user", "content": "hi"}],
                          max_tokens=32, stream=False)
        assert out == "Loaded after suspend!"
        assert len(srv.requests_for("openai")) == 3

        # Case 2: real active monotonic progression (no suspend jump) expires
        srv.clear_requests()
        srv.set_scenarios([
            {"status": 503, "body": {"error": {"message": "model is loading"}}},
            {"status": 503, "body": {"error": {"message": "model is loading"}}},
            {"status": 503, "body": {"error": {"message": "model is loading"}}},
            {"status": 503, "body": {"error": {"message": "model is loading"}}},
            {"status": 503, "body": {"error": {"message": "model is loading"}}},
        ])
        cfg.load_wait_seconds = 5.0
        client2 = LLMClient(cfg)

        def fake_sleep_active(seconds, cancel_event=None):
            del cancel_event
            fake_clock["wall"] += float(seconds)
            fake_clock["mono"] += float(seconds)

        monkeypatch.setattr(client2, "_sleep_cancelable", fake_sleep_active)
        with pytest.raises(LLMError) as exc:
            client2.chat([{"role": "user", "content": "hi"}],
                         max_tokens=32, stream=False)
        assert "still not ready" in str(exc.value)
