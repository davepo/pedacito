"""WP-9315 P1 (Slice 15A): Hardware-aware scheduling extensions.

Exercises the hardware-aware telemetry in ``pedacito.leases``, the pricing /
capacity planner in ``pedacito.delegation_plan`` and the integrated
``SubagentScheduler`` dispatch (sequential reuse, resident pairs, explicit
GPU/LAN parallel capacity, CPU-only limits and cancellation metrics).
"""
from __future__ import annotations

import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from pedacito import delegation_plan as dp
from pedacito import leases, roles, session_ctx, subagent
from pedacito.config import Config


LOCAL_A = "http://127.0.0.1:8080/v1"
LOCAL_B = "http://127.0.0.1:8081/v1"
LAN_A = "http://192.168.50.10:8080/v1"
LAN_B = "http://192.168.50.11:8080/v1"
HOSTED = "https://generativelanguage.googleapis.com/v1beta/openai"


@pytest.fixture(autouse=True)
def _reset_default():
    leases.reset_default_lease_manager()
    subagent._active_schedulers.clear()
    yield
    leases.reset_default_lease_manager()
    subagent._active_schedulers.clear()


def _wait_until(pred, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.01)
    return bool(pred())


def _fake_derive(mapping: dict[str, dict]):
    def _derive(cfg, profile, *, _policy_res=None):
        body = mapping.get(profile)
        if body is None:
            return None
        return SimpleNamespace(
            base_url=body.get("base_url", ""),
            model=body.get("model", profile),
            provider=body.get("provider", ""),
            max_output_tokens=700,
            price_input_per_mtok=0.0,
            price_output_per_mtok=0.0,
            price_cached_per_mtok=0.0,
            price_cache_write_per_mtok=0.0,
        )
    return _derive


def _cfg(base_url: str = "", model: str = "", profiles: dict | None = None,
         **kw) -> SimpleNamespace:
    d = dict(
        base_url=base_url, model=model, provider="", profiles=profiles or {},
        roles={}, max_concurrency=1, active_profile="",
        price_input_per_mtok=0.0, price_output_per_mtok=0.0,
        price_cached_per_mtok=0.0, price_cache_write_per_mtok=0.0,
        max_output_tokens=700, allow_subagents=True, allow_write=True,
        permission_mode="workspace-write", auto_route_allow_hosted=False,
        subagent_max_parallel=3,
    )
    d.update(kw)
    return SimpleNamespace(**d)


def _parent(tmp_path: Path, cfg, *, client=None, lease=None):
    root = tmp_path / "proj"
    root.mkdir(parents=True, exist_ok=True)
    ctx = session_ctx.SessionContext(root=root, cfg=cfg, mode="interactive")
    ctx.client = client
    ctx.model_lease = lease
    return ctx


def _client(url: str, model: str):
    cfg = SimpleNamespace(base_url=url, model=model, provider="",
                          max_concurrency=1, max_output_tokens=700)
    warmups: list[str] = []

    def warmup():
        warmups.append(model)

    return SimpleNamespace(cfg=cfg, headers={}, warmup=warmup,
                           warmups=warmups)


# --------------------------------------------------------------------------- #
# 1. leases telemetry: load/swap/queue/headroom/residency/cancel/foreground
# --------------------------------------------------------------------------- #

def test_lease_manager_measures_all_hardware_telemetry():
    mgr = leases.ModelLeaseManager()
    head = mgr.measure_headroom(SimpleNamespace(
        context_tokens=4096, model_size_bytes=2 * 1024 ** 3,
        _free_vram_mb=8192.0, _model_warm=False))
    assert head["vram_headroom_gb"] > 0
    assert head["kv_headroom_tokens"] > 0
    assert head["context_window"] > 0

    mgr.record_load_latency(1.25, model_id="m1", server_url=LOCAL_A)
    mgr.record_swap_latency(0.4, from_model="m0", to_model="m1")
    mgr.record_foreground_latency(0.012)
    mgr.record_verified_task(True, 3)
    mgr.record_verified_task(False, 1)

    held = mgr.acquire("s1", LOCAL_A, "m1",
                       cfg=SimpleNamespace(max_concurrency=1))
    got: dict[str, str] = {}

    def waiter():
        try:
            h = mgr.acquire("s2", LOCAL_A, "m2", timeout_s=5.0,
                            cfg=SimpleNamespace(max_concurrency=1),
                            foreground=True)
        except Exception as exc:                 # pragma: no cover
            got["h"] = type(exc).__name__
            return
        got["h"] = "acquired"
        h.release()

    t = threading.Thread(target=waiter)
    t.start()
    assert _wait_until(lambda: mgr.snapshot()["waiters"] != [])
    held.release()
    t.join(5)
    assert got.get("h") == "acquired"

    tel = mgr.telemetry()
    assert tel["load_latency"]["count"] == 1
    assert tel["load_latency_ms"] == pytest.approx(1250.0)
    assert tel["swap_latency"]["count"] == 1
    assert tel["swap_latency_ms"] == pytest.approx(400.0)
    assert tel["queue"]["count"] >= 1
    assert tel["queue"]["max_depth"] >= 1
    assert tel["kv_headroom_tokens"] == head["kv_headroom_tokens"]
    assert tel["vram_headroom_gb"] > 0
    assert tel["residency"]["count"] >= 1
    assert "m1" in tel["residency"]["observed_models"]
    assert tel["foreground"]["count"] >= 2
    assert tel["foreground"]["responsive"] is True
    assert tel["throughput"]["verified_tasks"] == 3
    assert tel["verified_tasks_per_hour"] >= 0
    # snapshot exposes the same additive telemetry
    assert mgr.snapshot()["metrics"]["load_latency"]["count"] == 1


def test_measure_headroom_respects_profile_vram_on_gpuless_host(monkeypatch):
    # Headless CI runner: the profiler sees RAM but no GPU, so the host
    # snapshot reports zero VRAM. The profile's measured free VRAM must win
    # over that snapshot instead of being masked by it (ubuntu-latest fix).
    from pedacito import profiler
    monkeypatch.setattr(profiler, "snapshot", lambda: {
        "ok": True, "available": True,
        "ram": {"total_gb": 16.0, "used_gb": 4.0, "free_gb": 12.0},
        "vram": {"total_gb": 0.0, "used_gb": 0.0, "free_gb": 0.0,
                 "cards": []},
        "vram_total_gb": 0.0, "vram_used_gb": 0.0,
    })
    head = leases.measure_hardware_headroom(SimpleNamespace(
        context_tokens=4096, model_size_bytes=2 * 1024 ** 3,
        _free_vram_mb=8192.0, _model_warm=False))
    assert head["vram_total_gb"] == 0.0
    assert head["vram_free_gb"] == pytest.approx(8.0)
    # 8192 MB free - 2048 MB cold weights = 6144 MB usable headroom.
    assert head["vram_headroom_gb"] == pytest.approx(6.0)
    assert head["kv_headroom_tokens"] > 0
    assert head["context_window"] > 0
    assert head["known"] is True
    # An explicit kwarg still wins over both the profile attribute and the
    # host snapshot.
    over = leases.measure_hardware_headroom(
        SimpleNamespace(_free_vram_mb=8192.0), free_vram_mb=1024.0)
    assert over["vram_headroom_gb"] == pytest.approx(1.0)


def test_lease_cancellation_and_timeout_metrics():
    mgr = leases.ModelLeaseManager()
    held = mgr.acquire("s1", LOCAL_A, "m1",
                       cfg=SimpleNamespace(max_concurrency=1))
    cancel = threading.Event()

    def want_cancel():
        try:
            mgr.acquire("s2", LOCAL_A, "m2", timeout_s=5.0,
                        cancel_event=cancel,
                        cfg=SimpleNamespace(max_concurrency=1))
        except RuntimeError:
            pass

    t = threading.Thread(target=want_cancel)
    t.start()
    assert _wait_until(lambda: mgr.snapshot()["waiters"] != [])
    cancel.set()
    t.join(5)
    held.release()
    tel = mgr.telemetry()
    assert tel["cancellations"]["total"] >= 1
    assert tel["cancellations"]["by_kind"].get("cancel_event", 0) >= 1


def test_cpu_only_isolated_pool_and_explicit_limit():
    cfg = SimpleNamespace(cpu_only=True, max_concurrency=1)
    mgr = leases.ModelLeaseManager()
    gpu = mgr.acquire("gpu", LOCAL_A, "gpu-model", cfg=cfg)
    cpu = mgr.acquire("cpu", LOCAL_B, "cpu-model", cfg=cfg)
    assert str(mgr._pool_key(LOCAL_B, cfg, model_id="cpu-model")).startswith("cpu:")
    # CPU-only second stream on the same endpoint respects its 1-stream limit.
    with pytest.raises(TimeoutError):
        mgr.acquire("cpu2", LOCAL_B, "cpu-other", cfg=cfg, timeout_s=0.15)
    cpu.release()
    gpu.release()
    # Explicit CPU concurrency > 1 is honoured.
    cfg2 = SimpleNamespace(cpu_only=True, max_concurrency=2)
    a = mgr.acquire("c1", LOCAL_B, "cpu-model", cfg=cfg2)
    b = mgr.acquire("c2", LOCAL_B, "cpu-model", cfg=cfg2)
    a.release()
    b.release()


# --------------------------------------------------------------------------- #
# 2. delegation_plan hardware capacity & option pricing
# --------------------------------------------------------------------------- #

def test_planner_prices_sequential_reuse_resident_pairs_and_parallel_lan():
    cfg = _cfg(LAN_A, "m1", profiles={})
    w = [
        {"worker_id": "1", "profile": "a", "model_id": "m1", "base_url": LAN_A},
        {"worker_id": "2", "profile": "b", "model_id": "m2", "base_url": LAN_B},
    ]
    cap = dp.detect_hardware_capacity(cfg, workers=w)
    assert cap.can_parallel is True
    assert cap.parallel_kind == "lan"
    seq = dp.price_sequential_reuse(w, cfg=cfg, capacity=cap)
    assert seq.allowed and not seq.parallel
    assert seq.load_count >= 1
    par = dp.price_parallel_dispatch(w, cfg=cfg, capacity=cap)
    assert par.allowed and par.parallel
    assert par.mode == "parallel_lan"
    assert par.estimated_seconds < seq.estimated_seconds
    decision = dp.plan_hardware_schedule(cfg, workers=w)
    assert decision.mode == "parallel_lan"
    assert decision.explicit_selection_preserved is True
    assert decision.capacity.can_parallel is True
    d = decision.to_dict()
    assert d["chosen"]["mode"] == "parallel_lan"
    assert {o["mode"] for o in d["options"]} >= {"sequential_reuse", "resident_pair"}

    # Two already-resident models on independent LAN servers -> resident pair
    # beats both sequential reuse and a cold parallel load.
    pair = dp.plan_hardware_schedule(
        cfg, workers=w,
        resident_models=[(LAN_A, "m1"), (LAN_B, "m2")],
    )
    assert pair.mode == "resident_pair"
    assert pair.options_by_mode["resident_pair"].load_count == 0
    assert pair.options_by_mode["resident_pair"].swap_count == 0
    assert pair.chosen.estimated_seconds <= pair.options_by_mode[
        "sequential_reuse"].estimated_seconds


def test_planner_refuses_parallel_without_independent_gpu_or_lan():
    # Same loopback host / unknown topology -> serialized.
    cfg = _cfg(LOCAL_A, "m1", profiles={})
    w = [
        {"worker_id": "1", "profile": "a", "model_id": "m1", "base_url": LOCAL_A},
        {"worker_id": "2", "profile": "b", "model_id": "m2", "base_url": LOCAL_B},
    ]
    cap = dp.detect_hardware_capacity(cfg, workers=w)
    assert cap.can_parallel is False
    par = dp.price_parallel_dispatch(w, cfg=cfg, capacity=cap)
    assert par.allowed is False
    assert "independent GPU or LAN" in par.reason or "single GPU" in par.reason
    decision = dp.plan_hardware_schedule(cfg, workers=w)
    assert decision.chosen.mode == "sequential_reuse"
    assert decision.chosen.parallel is False

    # Same explicit device on two loopback URLs is still one GPU.
    cfg_same = _cfg(LOCAL_A, "m1", profiles={}, gpu_devices={
        LOCAL_A: "gpu0", LOCAL_B: "gpu0"})
    w_same = [
        {"worker_id": "1", "model_id": "m1", "base_url": LOCAL_A,
         "gpu_device": "gpu0"},
        {"worker_id": "2", "model_id": "m2", "base_url": LOCAL_B,
         "gpu_device": "gpu0"},
    ]
    cap_same = dp.detect_hardware_capacity(cfg_same, workers=w_same)
    assert cap_same.can_parallel is False

    # Distinct explicit GPUs -> real independent parallel capacity.
    cfg_gpu = _cfg(LOCAL_A, "m1", profiles={}, gpu_devices={
        LOCAL_A: "gpu0", LOCAL_B: "gpu1"})
    w_gpu = [
        {"worker_id": "1", "model_id": "m1", "base_url": LOCAL_A,
         "gpu_device": "gpu0"},
        {"worker_id": "2", "model_id": "m2", "base_url": LOCAL_B,
         "gpu_device": "gpu1"},
    ]
    cap_gpu = dp.detect_hardware_capacity(cfg_gpu, workers=w_gpu)
    assert cap_gpu.can_parallel is True
    assert cap_gpu.parallel_kind == "independent_gpu"
    assert dp.plan_hardware_schedule(cfg_gpu, workers=w_gpu).mode == \
        "parallel_independent"


def test_planner_respects_cpu_only_and_explicit_selection_in_build_plan():
    cfg = Config()
    cfg.base_url = LOCAL_A
    cfg.model = "Qwen3-9B"
    cfg.active_profile = "qwen9"
    cfg.profiles = {
        "qwen9": {"model": "Qwen3-9B", "base_url": LOCAL_A},
        "qwen27": {"model": "Qwen3-27B", "base_url": LOCAL_A},
    }
    cfg.allow_subagents = True
    plan = dp.build_delegation_plan(
        cfg,
        parent_ref="qwen9",
        workers=[
            {"profile": "qwen9", "role": "explore", "brief": "a"},
            {"profile": "qwen27", "role": "explore", "brief": "b"},
        ],
        cpu_only=True,
    )
    assert plan.valid, plan.issues
    assert [w.profile.profile_name for w in plan.workers] == ["qwen9", "qwen27"]
    assert all(w.profile.cpu_only for w in plan.workers)
    assert plan.hardware_schedule is not None
    assert plan.hardware_schedule.cpu_only is True
    assert plan.hardware_schedule.parallel is False

    parsed = dp.parse_delegation_prompt(
        "Refactor in stages on CPU only with local Qwen 9B")
    assert parsed.cpu_only is True

    # Same model config with explicit CPU concurrency 2 is bounded by that.
    cfg.cpu_only = True
    cfg.max_concurrency = 2
    cap = dp.detect_hardware_capacity(cfg, workers=plan.workers)
    assert cap.cpu_only is True
    assert cap.cpu_concurrency == 2
    assert cap.can_parallel is True


# --------------------------------------------------------------------------- #
# 3. SubagentScheduler hardware-aware dispatch + telemetry
# --------------------------------------------------------------------------- #

def test_scheduler_measures_swap_load_cancellation_and_throughput(tmp_path, monkeypatch):
    from pedacito.llm import diagnostics

    mgr = leases.ModelLeaseManager()
    monkeypatch.setattr(roles, "derive_config", _fake_derive({
        "qwen9": {"base_url": LOCAL_A, "model": "Qwen3-9B"},
    }))
    cfg = _cfg(LOCAL_A, "Qwen3-27B", max_concurrency=1)
    parent = _parent(tmp_path, cfg,
                     client=_client(LOCAL_A, "Qwen3-27B"),
                     lease=mgr.acquire("parent", LOCAL_A, "Qwen3-27B", cfg=cfg))
    monkeypatch.setattr(
        diagnostics, "verified_unload_model",
        lambda c, cancel_event=None, verify_eviction=None, reason="model_swap":
        {"ok": True, "model": c.cfg.model, "unloaded": True,
         "verified": True, "skipped": False, "error": ""})

    def client_factory(child_cfg, spec):
        time.sleep(0.02)
        return _client(child_cfg.base_url, child_cfg.model)

    def runner(ctx, spec, evidence=None):
        return subagent.SubagentOutcome(spec.role, ctx.session_id, True,
                                        f"ok:{spec.brief}", [])

    specs = [
        subagent.SubagentSpec("general", "edit a", ("a.py",), profile="qwen9",
                              child_id="w1"),
        subagent.SubagentSpec("verifier", "verify", ("b.py",), profile="qwen9",
                              child_id="w2", depends_on=("w1",)),
    ]
    sched = subagent.SubagentScheduler(
        parent, specs, runner=runner, client_factory=client_factory, mgr=mgr)
    result = sched.run()
    assert all(o.ok for o in result.outcomes)
    assert all(o.verified for o in result.outcomes)
    tel = result.telemetry
    assert tel["load_latency"]["count"] >= 1
    assert tel["load_latency_ms"] >= 10.0
    assert tel["swap_latency"]["count"] >= 1
    assert "kv_headroom_tokens" in tel
    assert "vram_headroom_gb" in tel
    assert tel["residency"]["count"] >= 1
    assert "Qwen3-27B" in tel["residency"]["resident_models"]
    assert tel["queue"]["count"] >= 1
    assert tel["foreground"]["count"] >= 1
    assert tel["cancellations"]["total"] >= 0
    assert tel["throughput"]["verified_tasks"] == 2
    assert tel["verified_tasks_per_hour"] > 0
    assert sched.telemetry()["schedule"]["mode"] == "sequential_reuse"
    parent.model_lease.release()
    assert mgr.snapshot()["handoffs"] == []


def test_scheduler_cancel_records_cancellation_metric(tmp_path):
    cfg = _cfg(LOCAL_A, "")
    parent = _parent(tmp_path, cfg)
    started = threading.Event()
    release = threading.Event()

    def runner(ctx, spec, evidence=None):
        if spec.child_id == "1":
            started.set()
            release.wait(timeout=10)
            return subagent.SubagentOutcome(spec.role, ctx.session_id, True,
                                            "late", [])
        return subagent.SubagentOutcome(spec.role, ctx.session_id, True,
                                        "sibling", [])

    sched = subagent.SubagentScheduler(
        parent,
        [subagent.SubagentSpec("explore", "slow", ("a/**",), child_id="1"),
         subagent.SubagentSpec("explore", "fast", ("b/**",), child_id="2")],
        runner=runner, max_workers=1)
    t = threading.Thread(target=sched.run)
    t.start()
    assert started.wait(5)
    sched.cancel_child("1")
    release.set()
    t.join(10)
    tel = sched.telemetry()
    assert tel["cancellations"]["total"] >= 1
    assert sched.run_result.outcomes[0].status == "cancelled"


def test_scheduler_parallel_lan_inference_and_serializes_single_loopback(
        tmp_path, monkeypatch):
    from pedacito.llm import diagnostics
    monkeypatch.setattr(
        diagnostics, "verified_unload_model",
        lambda c, cancel_event=None, verify_eviction=None, reason="model_swap":
        {"ok": True, "model": c.cfg.model, "unloaded": True,
         "verified": True, "skipped": False, "error": ""})
    mgr = leases.ModelLeaseManager()  # default single_gpu_pool=True
    _fake = _fake_derive({
        "lan_a": {"base_url": LAN_A, "model": "Model-A"},
        "lan_b": {"base_url": LAN_B, "model": "Model-B"},
        "loc_a": {"base_url": LOCAL_A, "model": "Model-A"},
        "loc_b": {"base_url": LOCAL_B, "model": "Model-B"},
    })
    monkeypatch.setattr(roles, "derive_config", _fake)

    def _run_pair(profiles, urls, expect_parallel):
        cfg = _cfg(urls[0], "Model-A", max_concurrency=1)
        parent = _parent(tmp_path / profiles[0], cfg)
        lock = threading.Lock()
        active = {"now": 0, "max": 0}
        barrier = threading.Barrier(2, timeout=5.0) if expect_parallel else None

        def client_factory(child_cfg, spec):
            return _client(child_cfg.base_url, child_cfg.model)

        def runner(ctx, spec, evidence=None):
            with lock:
                active["now"] += 1
                active["max"] = max(active["max"], active["now"])
            if barrier is not None:
                barrier.wait()
            else:
                time.sleep(0.05)
            with lock:
                active["now"] -= 1
            return subagent.SubagentOutcome(spec.role, ctx.session_id, True,
                                            "ok", [])

        specs = [
            subagent.SubagentSpec("explore", "a", ("a/**",),
                                  profile=profiles[0], child_id="a"),
            subagent.SubagentSpec("explore", "b", ("b/**",),
                                  profile=profiles[1], child_id="b"),
        ]
        sched = subagent.SubagentScheduler(
            parent, specs, runner=runner, client_factory=client_factory,
            mgr=mgr, max_workers=2)
        res = sched.run()
        assert all(o.ok for o in res.outcomes)
        return sched, res, active["max"]

    sched_lan, res_lan, max_lan = _run_pair(
        ("lan_a", "lan_b"), (LAN_A, LAN_B), expect_parallel=True)
    assert max_lan == 2
    assert res_lan.telemetry["schedule"]["mode"] == "parallel_lan"
    assert len(sched_lan.capacity.lan_endpoints) >= 2
    assert mgr.snapshot()["active_leases"] == []

    sched_loc, res_loc, max_loc = _run_pair(
        ("loc_a", "loc_b"), (LOCAL_A, LOCAL_B), expect_parallel=False)
    assert max_loc == 1
    assert res_loc.telemetry["schedule"]["parallel"] is False
    assert res_loc.telemetry["schedule"]["mode"] == "sequential_reuse"


def test_scheduler_resident_pair_runs_without_unload(tmp_path, monkeypatch):
    from pedacito.llm import diagnostics

    mgr = leases.ModelLeaseManager()
    monkeypatch.setattr(roles, "derive_config", _fake_derive({
        "lan_a": {"base_url": LAN_A, "model": "Model-A"},
        "lan_b": {"base_url": LAN_B, "model": "Model-B"},
    }))
    unloaded: list[str] = []
    monkeypatch.setattr(
        diagnostics, "verified_unload_model",
        lambda c, cancel_event=None, verify_eviction=None, reason="model_swap":
        (unloaded.append(c.cfg.model) or {
            "ok": True, "model": c.cfg.model, "unloaded": True,
            "verified": True, "skipped": False, "error": ""}))
    cfg = _cfg(LAN_A, "Model-A", max_concurrency=1,
               loaded_models={LAN_A: ["Model-A"], LAN_B: ["Model-B"]})
    parent = _parent(tmp_path, cfg)

    def client_factory(child_cfg, spec):
        return _client(child_cfg.base_url, child_cfg.model)

    def runner(ctx, spec, evidence=None):
        return subagent.SubagentOutcome(spec.role, ctx.session_id, True,
                                        "ok", [])

    specs = [
        subagent.SubagentSpec("explore", "a", ("a/**",), profile="lan_a",
                              child_id="a"),
        subagent.SubagentSpec("explore", "b", ("b/**",), profile="lan_b",
                              child_id="b"),
    ]
    sched = subagent.SubagentScheduler(
        parent, specs, runner=runner, client_factory=client_factory,
        mgr=mgr, max_workers=2)
    res = sched.run()
    assert all(o.ok for o in res.outcomes)
    assert res.telemetry["schedule"]["mode"] == "resident_pair"
    assert unloaded == []
    assert mgr.snapshot()["active_leases"] == []


def test_scheduler_cpu_only_limit_serializes_default_workers(tmp_path, monkeypatch):
    mgr = leases.ModelLeaseManager()
    monkeypatch.setattr(roles, "derive_config", _fake_derive({
        "cpu": {"base_url": LOCAL_A, "model": "CpuModel",
                "cpu_only": True, "max_concurrency": 1},
    }))
    cfg = _cfg(LOCAL_A, "CpuModel", max_concurrency=1, profiles={
        "cpu": {"base_url": LOCAL_A, "model": "CpuModel",
                "cpu_only": True, "max_concurrency": 1}})
    parent = _parent(tmp_path, cfg)
    lock = threading.Lock()
    active = {"now": 0, "max": 0}

    def client_factory(child_cfg, spec):
        return _client(child_cfg.base_url, child_cfg.model)

    def runner(ctx, spec, evidence=None):
        with lock:
            active["now"] += 1
            active["max"] = max(active["max"], active["now"])
        time.sleep(0.12)
        with lock:
            active["now"] -= 1
        return subagent.SubagentOutcome(spec.role, ctx.session_id, True, "ok", [])

    specs = [
        subagent.SubagentSpec("explore", "a", ("a/**",), profile="cpu",
                              child_id="a"),
        subagent.SubagentSpec("explore", "b", ("b/**",), profile="cpu",
                              child_id="b"),
    ]
    sched = subagent.SubagentScheduler(
        parent, specs, runner=runner, client_factory=client_factory,
        mgr=mgr, max_workers=2)
    res = sched.run()
    assert all(o.ok for o in res.outcomes)
    assert active["max"] == 1
    assert res.telemetry["schedule"]["cpu_only"] is True
    assert res.telemetry["schedule"]["parallel"] is False

def test_scheduler_parallel_independent_gpus_uses_disjoint_devices(
        tmp_path, monkeypatch):
    from pedacito.llm import diagnostics
    monkeypatch.setattr(
        diagnostics, "verified_unload_model",
        lambda c, cancel_event=None, verify_eviction=None, reason="model_swap":
        {"ok": True, "model": c.cfg.model, "unloaded": True,
         "verified": True, "skipped": False, "error": ""})
    mgr = leases.ModelLeaseManager()  # explicit device assignments split pools
    monkeypatch.setattr(roles, "derive_config", _fake_derive({
        "gpu_a": {"base_url": LOCAL_A, "model": "Model-A"},
        "gpu_b": {"base_url": LOCAL_B, "model": "Model-B"},
    }))
    cfg = _cfg(LOCAL_A, "Model-A", max_concurrency=1, gpu_devices={
        LOCAL_A: "gpu0", LOCAL_B: "gpu1"})
    parent = _parent(tmp_path, cfg)
    lock = threading.Lock()
    active = {"now": 0, "max": 0}
    barrier = threading.Barrier(2, timeout=5.0)

    def client_factory(child_cfg, spec):
        return _client(child_cfg.base_url, child_cfg.model)

    def runner(ctx, spec, evidence=None):
        with lock:
            active["now"] += 1
            active["max"] = max(active["max"], active["now"])
        barrier.wait()
        with lock:
            active["now"] -= 1
        return subagent.SubagentOutcome(spec.role, ctx.session_id, True, "ok", [])

    specs = [
        subagent.SubagentSpec("explore", "a", ("a/**",), profile="gpu_a",
                              child_id="a"),
        subagent.SubagentSpec("explore", "b", ("b/**",), profile="gpu_b",
                              child_id="b"),
    ]
    sched = subagent.SubagentScheduler(
        parent, specs, runner=runner, client_factory=client_factory,
        mgr=mgr, max_workers=2)
    res = sched.run()
    assert all(o.ok for o in res.outcomes)
    assert active["max"] == 2
    assert res.telemetry["schedule"]["mode"] == "parallel_independent"
    assert res.telemetry["schedule"]["capacity"]["parallel_kind"] == "independent_gpu"
    assert mgr.snapshot()["active_leases"] == []
