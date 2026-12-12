"""WP-9007: lease/eviction coordination, cross-platform hardware telemetry and
router hardening (ARCH-14, ARCH-15, ARCH-27 VRAM, U-01, B-07).

Covers:

* leases.py -- atomic grant+register, release_session waiter cancellation (no
  300s hang), exclusive/aged-head starvation guards, early ``lease_waiting``,
  offline pin preservation, and the ``eviction_lease`` TOCTOU guard.
* servers.py -- lease-vetoed unload (never posts), the eviction guard held
  across the HTTP handshake, leased+pinned coexistence in the auto-evict
  handshake, provider-aware local classification, and the cross-platform
  RAM/VRAM readers (nvidia-smi, rocm-smi, GlobalMemoryStatusEx, WMI,
  sysctl/vm_stat, Apple Silicon unified budget) through injected seams.
* llm/diagnostics.py -- ``unload_model`` respects the lease veto.
* semantic_router.py -- load lock, vectors-before-publish, true offline
  ``local_files_only`` (no unconsented download), partial-snapshot cache
  resolution, retry-on-env-change, and the local_files_only-aware cache key.
* cost_router.py -- verified cheap-helper swaps only, DeepSeek reasoner
  circularity fix, explicit service-tier validation.
* intent_router.py -- U-01 quoted/disclaimer scoping on long prompts, the
  mixed edit+explain directive, B-07 thinking-directive gating, and the
  hybrid/autonomous semantic mutation floor.

Everything is hermetic: no network, no real server, no GPU reader subprocess.
"""
from __future__ import annotations

import ctypes
import dataclasses
import hashlib
import json
import math
import random
import sys
import threading
import time
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import cost_router, intent_router, leases, providers  # noqa: E402
from pedacito import semantic_router as sem  # noqa: E402
from pedacito import servers, session_ctx  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.llm import diagnostics  # noqa: E402

LOCAL = "http://127.0.0.1:1234/v1"
OTHER = "http://127.0.0.1:8000/v1"
GIB = 1024 ** 3


@pytest.fixture(autouse=True)
def _isolate_singletons():
    leases.reset_default_lease_manager()
    sem.reset_router_cache()
    yield
    leases.reset_default_lease_manager()
    sem.reset_router_cache()


def _wait_until(cond, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(0.01)
    return False


def _clock():
    state = {"t": 0.0}

    def now():
        return state["t"]

    now.state = state
    return now


# --------------------------------------------------------------------------- #
# leases.py (ARCH-14)
# --------------------------------------------------------------------------- #

def test_grant_registers_lease_atomically():
    """The pool grant and the _leases registration happen in one lock section:
    there is no window where the pool counts a lease that can_evict /
    release_session cannot see."""
    mgr = leases.ModelLeaseManager()
    original = mgr._grant
    registered_at_grant = []

    def spy(pool, waiter):
        original(pool, waiter)
        registered_at_grant.append(waiter.record.lease_id in mgr._leases)

    mgr._grant = spy
    handle = mgr.acquire("s1", LOCAL, "model-a")
    assert registered_at_grant == [True]
    assert not mgr.can_evict(LOCAL, "model-a")
    snap = mgr.snapshot()
    assert [rec["lease_id"] for rec in snap["active_leases"]] == [handle.lease_id]
    handle.release()
    assert mgr.can_evict(LOCAL, "model-a")


def test_release_session_cancels_queued_waiter_immediately():
    """A queued acquire whose session is released raises at once instead of
    hanging until the 300s acquire timeout."""
    mgr = leases.ModelLeaseManager()
    holder = mgr.acquire("s1", LOCAL, "model-a")
    outcome = {}

    def waiter():
        try:
            mgr.acquire("s2", LOCAL, "model-b", timeout_s=300)
            outcome["result"] = "acquired"
        except RuntimeError as exc:
            outcome["result"] = str(exc)

    thread = threading.Thread(target=waiter, daemon=True)
    thread.start()
    assert _wait_until(lambda: mgr.wait_state("s2") is not None)
    mgr.release_session("s2")
    thread.join(timeout=5)
    assert not thread.is_alive(), "release_session left the waiter hanging"
    assert outcome["result"] == "lease acquisition cancelled"
    assert mgr.wait_state("s2") is None
    holder.release()


def test_exclusive_waiter_blocks_same_key_sharing():
    """An exclusive waiter (calibrate / models scan) at the queue head stops
    further same-key sharing so the pool can drain toward it."""
    mgr = leases.ModelLeaseManager()
    holder = mgr.acquire("s1", LOCAL, "model-a")
    got = {}

    def exclusive():
        got["ex"] = mgr.acquire("calibrate", LOCAL, "model-a",
                                exclusive=True, timeout_s=10)

    t_ex = threading.Thread(target=exclusive, daemon=True)
    t_ex.start()
    assert _wait_until(lambda: mgr.wait_state("calibrate") is not None)

    def shared():
        try:
            got["shared"] = mgr.acquire("s2", LOCAL, "model-a", timeout_s=0.3)
        except TimeoutError:
            got["shared"] = "timeout"

    t_sh = threading.Thread(target=shared, daemon=True)
    t_sh.start()
    t_sh.join(timeout=5)
    assert got["shared"] == "timeout", "same-key sharing starved the exclusive"
    holder.release()
    t_ex.join(timeout=5)
    assert got["ex"].exclusive is True
    got["ex"].release()


def test_aged_cross_model_waiter_overtakes_cache_affinity():
    """A cross-model waiter whose priority+aging catches up with the same-key
    affinity score wins the pool next (bounded starvation)."""
    mgr = leases.ModelLeaseManager()
    clock = _clock()
    mgr._clock = clock
    holder = mgr.acquire("s1", LOCAL, "model-a")
    got = {}

    def want_b():
        got["b"] = mgr.acquire("s2", LOCAL, "model-b", timeout_s=0)

    t_b = threading.Thread(target=want_b, daemon=True)
    t_b.start()
    assert _wait_until(lambda: mgr.wait_state("s2") is not None)
    clock.state["t"] = 3.0      # b: 20 + 30 aging = 50 > a: 20 + 10 affinity

    def want_a():
        got["a"] = mgr.acquire("s3", LOCAL, "model-a", timeout_s=0)

    t_a = threading.Thread(target=want_a, daemon=True)
    t_a.start()
    assert _wait_until(lambda: mgr.wait_state("s3") is not None)
    holder.release()
    t_b.join(timeout=5)
    assert isinstance(got.get("b"), leases.LeaseHandle), "aged waiter starved"
    assert mgr.wait_state("s3") is not None, "affinity jumped the aged head"
    got["b"].release()
    t_a.join(timeout=5)
    assert isinstance(got.get("a"), leases.LeaseHandle)
    got["a"].release()


def test_lease_waiting_emitted_before_the_block():
    """The UI sees ``lease_waiting`` while the session is queued, not only
    after the lease finally lands."""
    mgr = leases.ModelLeaseManager()
    holder = mgr.acquire("s1", LOCAL, "model-a")
    events = []

    class Bus:
        def emit(self, kind, **payload):
            events.append(kind)

    ctx = SimpleNamespace(event_bus=Bus(), run_budget=None)
    got = {}

    def waiter():
        with session_ctx.use_session(ctx):
            got["h"] = mgr.acquire("s2", LOCAL, "model-b", timeout_s=10)

    thread = threading.Thread(target=waiter, daemon=True)
    thread.start()
    assert _wait_until(lambda: "lease_waiting" in events)
    assert "lease_acquired" not in events, "waiting must precede the grant"
    assert mgr.wait_state("s2") is not None
    holder.release()
    thread.join(timeout=5)
    assert events == ["lease_waiting", "lease_acquired"]
    got["h"].release()


def test_reconcile_keeps_pins_while_server_offline():
    mgr = leases.ModelLeaseManager()
    states = [{"base_url": LOCAL, "online": False, "loaded_models": []}]
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(servers, "pin_server_model",
                   lambda *a, **k: {"ok": True})
        mp.setattr(servers, "list_server_states", lambda cfg, **k: states)
        mgr.pin(LOCAL, "model-a")
        assert not mgr.can_evict(LOCAL, "model-a")
        out = mgr.reconcile(Config())
        assert out["stale_cleared"] == 0
        assert not mgr.can_evict(LOCAL, "model-a"), "offline wipe dropped the pin"
        # Back online with the model gone: the pin IS stale now.
        states[0] = {"base_url": LOCAL, "online": True, "loaded_models": []}
        out = mgr.reconcile(Config())
        assert out["stale_cleared"] == 1
        assert mgr.can_evict(LOCAL, "model-a")


def test_eviction_lease_blocks_new_grants_and_second_eviction():
    """The guard closes the TOCTOU window: between the eviction check and the
    unload landing, new acquisitions queue and a second eviction is refused."""
    mgr = leases.ModelLeaseManager()
    got = {}

    def grab():
        got["h"] = mgr.acquire("s1", LOCAL, "model-a", timeout_s=10)

    with mgr.eviction_lease(LOCAL, "model-a") as allowed:
        assert allowed is True
        assert not mgr.can_evict(LOCAL, "model-a")
        with mgr.eviction_lease(LOCAL, "model-a") as again:
            assert again is False
        thread = threading.Thread(target=grab, daemon=True)
        thread.start()
        assert _wait_until(lambda: mgr.wait_state("s1") is not None)
        assert "h" not in got, "grant slipped in during the eviction guard"
    thread.join(timeout=5)
    assert isinstance(got.get("h"), leases.LeaseHandle)
    got["h"].release()
    assert mgr.can_evict(LOCAL, "model-a")


def test_eviction_lease_server_wide_guard():
    mgr = leases.ModelLeaseManager()
    with mgr.eviction_lease(LOCAL) as allowed:
        assert allowed is True
        assert not mgr.can_evict(LOCAL, "any-model")
        assert not mgr.can_evict(LOCAL)
    assert mgr.can_evict(LOCAL, "any-model")


def test_eviction_lease_refuses_leased_model_and_never_drains_it():
    mgr = leases.ModelLeaseManager()
    holder = mgr.acquire("s1", LOCAL, "model-a")
    with mgr.eviction_lease(LOCAL, "model-a") as allowed:
        assert allowed is False
    assert len(mgr.snapshot()["active_leases"]) == 1, "guard drained a lease"
    # An unrelated model's guard never stalls on the busy session either.
    with mgr.eviction_lease(LOCAL, "model-b") as allowed:
        assert allowed is True
    holder.release()


def test_eviction_guard_released_when_body_raises():
    mgr = leases.ModelLeaseManager()
    with pytest.raises(RuntimeError):
        with mgr.eviction_lease(LOCAL, "model-a") as allowed:
            assert allowed is True
            raise RuntimeError("unload failed")
    assert mgr.can_evict(LOCAL, "model-a")
    handle = mgr.acquire("s1", LOCAL, "model-a")
    handle.release()


# --------------------------------------------------------------------------- #
# servers.py eviction coordination (ARCH-14)
# --------------------------------------------------------------------------- #

def test_unload_server_model_refuses_leased_model_without_posting(monkeypatch):
    holder = leases.default_lease_manager().acquire("s1", LOCAL, "model-a")
    calls = []

    def fake_action(server, action, model, config):
        calls.append((action, model))
        return {"ok": True, "action": action, "model": model}

    monkeypatch.setattr(servers, "_server_action", fake_action)
    server = {"name": "lemonade", "kind": "lemonade", "base_url": LOCAL}
    result = servers.unload_server_model(server, "model-a")
    assert result["ok"] is False
    assert result["skipped"] is True
    assert "leased" in result["detail"]
    assert calls == [], "lease veto fell through to the HTTP unload"
    holder.release()


def test_unload_holds_eviction_guard_across_the_http_handshake(monkeypatch):
    """A session cannot acquire the model between the protection check and
    the unload landing: the guard is held for the whole _server_action call."""
    mgr = leases.default_lease_manager()
    seen = {}
    got = {}
    thread = None

    def fake_action(server, action, model, config):
        seen["can_evict_during_action"] = mgr.can_evict(LOCAL, "model-a")

        def grab():
            got["h"] = mgr.acquire("s1", LOCAL, "model-a", timeout_s=10)

        nonlocal thread
        thread = threading.Thread(target=grab, daemon=True)
        thread.start()
        # The acquisition must QUEUE behind the in-flight eviction guard.
        assert _wait_until(lambda: mgr.wait_state("s1") is not None), \
            "grant slipped in during the eviction guard"
        assert "h" not in got
        return {"ok": True, "action": action, "model": model}

    monkeypatch.setattr(servers, "_server_action", fake_action)
    server = {"name": "lemonade", "kind": "lemonade", "base_url": LOCAL}
    result = servers.unload_server_model(server, "model-a")
    assert result["ok"] is True
    assert seen["can_evict_during_action"] is False
    thread.join(timeout=5)
    assert isinstance(got.get("h"), leases.LeaseHandle)
    got["h"].release()


def test_evict_other_local_servers_skips_leased_and_pinned_together(monkeypatch):
    target = {"name": "strata", "kind": "strata", "provider": "strata",
              "base_url": "http://127.0.0.1:8001/v1", "online": True,
              "loaded_models": ["qwen3.8-flash"], "active": True}
    mixed = {"name": "lemonade", "kind": "lemonade", "provider": "lemonade",
             "base_url": OTHER, "online": True,
             "loaded_models": ["keep-leased", "keep-pinned", "drop"],
             "pinned_models": ["keep-pinned"], "active": False}
    monkeypatch.setattr(servers, "list_server_states",
                        lambda cfg, timeout=servers.PROBE_TIMEOUT:
                        [target, mixed])
    monkeypatch.setattr(servers, "get_hardware_memory",
                        lambda *a, **k: {"ram": {"used_gb": 1.0, "total_gb": 2.0},
                                         "vram": {"used_gb": 1.0, "total_gb": 2.0}})
    unloaded = []

    def fake_unload(state, model="", config=None):
        unloaded.append((state.get("name"), model))
        return {"ok": True, "server": state.get("name"), "action": "unload"}

    monkeypatch.setattr(servers, "unload_server_model", fake_unload)
    holder = leases.default_lease_manager().acquire("s1", OTHER, "keep-leased")
    cfg = Config()
    cfg.auto_evict_servers = True
    result = servers.evict_other_local_servers("strata", cfg, wait_seconds=0)
    assert result["ok"] is True
    assert unloaded == [("lemonade", "drop")]
    reasons = " ".join(result["skipped"])
    assert "lemonade (leased: keep-leased)" in reasons
    assert "lemonade (pinned: keep-pinned)" in reasons
    holder.release()


def test_configured_local_servers_passes_provider_to_is_local_url(monkeypatch):
    seen = []
    original = servers.is_local_url

    def spy(base_url, provider=""):
        seen.append((base_url, provider))
        return original(base_url, provider)

    monkeypatch.setattr(servers, "is_local_url", spy)
    cfg = Config()
    cfg.base_url = "https://api.example.com/v1"    # hosted: not a local row
    cfg.profiles = {"gpu": {"base_url": "http://gpu-box.internal:8000/v1",
                            "model": "m", "provider": "lemonade"}}
    cfg.active_profile = ""
    rows = servers.configured_local_servers(cfg)
    assert ("http://gpu-box.internal:8000/v1", "lemonade") in seen
    assert [r["base_url"] for r in rows] == ["http://gpu-box.internal:8000/v1"]


# --------------------------------------------------------------------------- #
# servers.py cross-platform hardware telemetry (ARCH-27)
# --------------------------------------------------------------------------- #

def test_hardware_memory_linux_sysfs_shape(tmp_path):
    meminfo = tmp_path / "meminfo"
    meminfo.write_text(
        "MemTotal:       16777216 kB\nMemAvailable:    4194304 kB\n",
        encoding="utf-8")
    drm = tmp_path / "drm"
    dev = drm / "card0" / "device"
    dev.mkdir(parents=True)
    (dev / "mem_info_vram_total").write_text(str(8 * GIB), encoding="utf-8")
    (dev / "mem_info_vram_used").write_text(str(2 * GIB), encoding="utf-8")
    mem = servers.get_hardware_memory(meminfo_path=meminfo, drm_root=drm)
    assert mem["ram"]["total_gb"] == 16.0
    assert mem["ram"]["available_gb"] == 4.0
    assert mem["ram"]["used_gb"] == 12.0
    assert mem["vram"]["total_gb"] == 8.0
    assert mem["vram"]["used_gb"] == 2.0
    assert mem["vram"]["percent"] == 25.0
    assert mem["gpus"][0]["card"] == "card0"
    assert mem["available"] is True
    assert mem["unified"] is False


def test_hardware_memory_injected_paths_never_run_subprocess_readers(
        monkeypatch, tmp_path):
    """Injected paths (args or patched constants) pin the reader to sysfs:
    no nvidia-smi/rocm-smi/WMI subprocess may run (rocm-smi IS on PATH here)."""
    monkeypatch.setattr(servers, "MEMINFO_PATH", tmp_path / "missing")
    monkeypatch.setattr(servers, "DRM_ROOT", tmp_path / "missing-drm")

    def boom(argv, timeout=servers.READER_TIMEOUT):
        raise AssertionError(f"subprocess reader ran under injection: {argv}")

    monkeypatch.setattr(servers, "_run_reader", boom)
    monkeypatch.setattr(servers.shutil, "which",
                        lambda name: "/opt/rocm/bin/" + name)
    mem = servers.get_hardware_memory()
    assert mem["available"] is False
    assert mem["unified"] is False
    assert mem["ram"]["total_gb"] == 0.0
    assert mem["vram"]["cards"] == []


def _patch_default_paths(monkeypatch, tmp_path):
    """Point the module constants AND their defaults at tmp paths so the
    cross-platform branch still runs (injected == False) on fake files."""
    meminfo = tmp_path / "meminfo"
    drm = tmp_path / "drm"
    drm.mkdir()
    monkeypatch.setattr(servers, "MEMINFO_PATH", meminfo)
    monkeypatch.setattr(servers, "_DEFAULT_MEMINFO", meminfo)
    monkeypatch.setattr(servers, "DRM_ROOT", drm)
    monkeypatch.setattr(servers, "_DEFAULT_DRM", drm)
    return meminfo, drm


def test_hardware_memory_linux_combines_drm_and_nvidia_smi(monkeypatch, tmp_path):
    monkeypatch.setattr(servers.sys, "platform", "linux")
    monkeypatch.setattr(servers.os, "name", "posix")
    meminfo, drm = _patch_default_paths(monkeypatch, tmp_path)
    meminfo.write_text(
        "MemTotal:       16777216 kB\nMemAvailable:    8388608 kB\n",
        encoding="utf-8")
    amd = drm / "card0" / "device"
    amd.mkdir(parents=True)
    (amd / "mem_info_vram_total").write_text(str(8 * GIB), encoding="utf-8")
    (amd / "mem_info_vram_used").write_text(str(1 * GIB), encoding="utf-8")
    nvidia = drm / "card1" / "device"
    nvidia.mkdir(parents=True)
    (nvidia / "vendor").write_text("0x10de", encoding="utf-8")     # NVIDIA node, no amdgpu counters
    monkeypatch.setattr(servers, "_nvidia_smi_cards", lambda: [
        {"card": "nvidia0", "total_gb": 24.0, "used_gb": 1.0, "percent": 4.2}])
    mem = servers.get_hardware_memory()
    names = {c["card"] for c in mem["vram"]["cards"]}
    assert names == {"card0", "nvidia0"}
    assert mem["vram"]["total_gb"] == 32.0
    assert mem["unified"] is False


def test_hardware_memory_linux_rocm_fallback(monkeypatch, tmp_path):
    monkeypatch.setattr(servers.sys, "platform", "linux")
    monkeypatch.setattr(servers.os, "name", "posix")
    _patch_default_paths(monkeypatch, tmp_path)
    monkeypatch.setattr(servers, "_nvidia_smi_cards", lambda: [])
    monkeypatch.setattr(servers, "_rocm_smi_cards", lambda: [
        {"card": "card0", "total_gb": 16.0, "used_gb": 2.0, "percent": 12.5}])
    mem = servers.get_hardware_memory()
    assert mem["vram"]["total_gb"] == 16.0
    assert mem["vram"]["cards"][0]["card"] == "card0"


def test_nvidia_smi_cards_parse_csv(monkeypatch):
    monkeypatch.setattr(servers.shutil, "which",
                        lambda name: "/usr/bin/nvidia-smi"
                        if name == "nvidia-smi" else None)
    monkeypatch.setattr(servers, "_run_reader",
                        lambda argv, timeout=servers.READER_TIMEOUT:
                        "0, 24576, 1024\n1, 8192, 0\n")
    cards = servers._nvidia_smi_cards()
    assert [c["card"] for c in cards] == ["nvidia0", "nvidia1"]
    assert cards[0]["total_gb"] == 24.0
    assert cards[0]["used_gb"] == 1.0
    assert cards[1]["total_gb"] == 8.0
    assert cards[1]["used_gb"] == 0.0


def test_nvidia_smi_absent_is_empty(monkeypatch):
    monkeypatch.setattr(servers.shutil, "which", lambda name: None)
    assert servers._nvidia_smi_cards() == []


def test_rocm_smi_cards_parse_json(monkeypatch):
    monkeypatch.setattr(servers.shutil, "which",
                        lambda name: "/opt/rocm/bin/rocm-smi"
                        if name == "rocm-smi" else None)
    payload = {"card0": {"VRAM Total Memory (B)": 8 * GIB,
                         "VRAM Total Used Memory (B)": 1 * GIB}}
    monkeypatch.setattr(servers, "_run_reader",
                        lambda argv, timeout=servers.READER_TIMEOUT:
                        json.dumps(payload))
    cards = servers._rocm_smi_cards()
    assert cards == [{"card": "card0", "total_gb": 8.0, "used_gb": 1.0,
                      "percent": 12.5}]


def test_windows_ram_gb_globalmemory_statusex(monkeypatch):
    class _Kernel32:
        @staticmethod
        def GlobalMemoryStatusEx(ptr):
            status = ptr._obj
            status.ullTotalPhys = 32 * GIB
            status.ullAvailPhys = 8 * GIB
            return 1

    monkeypatch.setattr(ctypes, "windll",
                        SimpleNamespace(kernel32=_Kernel32), raising=False)
    total, avail = servers._windows_ram_gb()
    assert total == pytest.approx(32.0)
    assert avail == pytest.approx(8.0)

    class _Failing:
        @staticmethod
        def GlobalMemoryStatusEx(ptr):
            return 0

    monkeypatch.setattr(ctypes, "windll",
                        SimpleNamespace(kernel32=_Failing), raising=False)
    assert servers._windows_ram_gb() == (0.0, 0.0)


def test_wmi_video_cards_wmic_and_powershell_fallback(monkeypatch):
    wmic_csv = "Node,AdapterRAM,Name\nMYPC,4294967296,AMD Radeon RX\n"
    monkeypatch.setattr(servers, "_run_reader",
                        lambda argv, timeout=servers.READER_TIMEOUT:
                        wmic_csv if argv[0] == "wmic" else "")
    cards = servers._wmi_video_cards()
    assert cards[0]["total_gb"] == 4.0      # DWORD cap reported honestly
    assert cards[0]["used_gb"] == 0.0

    ps_json = json.dumps([{"Name": "AMD Radeon", "AdapterRAM": 8 * GIB}])
    monkeypatch.setattr(servers, "_run_reader",
                        lambda argv, timeout=servers.READER_TIMEOUT:
                        "" if argv[0] == "wmic" else ps_json)
    cards = servers._wmi_video_cards()
    assert cards[0]["total_gb"] == 8.0


_VM_STAT = (
    "Mach Virtual Memory Statistics: (page size of 16384 bytes)\n"
    "Pages free:                              100000.\n"
    "Pages active:                            200000.\n"
    "Pages inactive:                           50000.\n"
    "Pages speculative:                        25000.\n"
    "Pages purgeable:                          10000.\n"
)


def test_macos_ram_gb_sysctl_and_vm_stat(monkeypatch):
    monkeypatch.setattr(servers.shutil, "which",
                        lambda name: "/usr/sbin/" + name
                        if name in ("sysctl", "vm_stat") else None)

    def reader(argv, timeout=servers.READER_TIMEOUT):
        if argv[-1] == "hw.memsize":
            return str(32 * GIB)
        if argv[0].endswith("vm_stat"):
            return _VM_STAT
        return ""

    monkeypatch.setattr(servers, "_run_reader", reader)
    total, avail = servers._macos_ram_gb()
    assert total == pytest.approx(32.0)
    expected = (100000 + 50000 + 25000 + 10000) * 16384 / GIB
    assert avail == pytest.approx(expected, abs=0.01)


def test_apple_silicon_gpu_budget(monkeypatch):
    answers = {"hw.optional.arm64": "1", "iogpu.wired_limit_mb": "24576"}
    monkeypatch.setattr(servers.shutil, "which",
                        lambda name: "/usr/sbin/sysctl"
                        if name == "sysctl" else None)
    monkeypatch.setattr(servers, "_run_reader",
                        lambda argv, timeout=servers.READER_TIMEOUT:
                        answers.get(argv[-1], ""))
    assert servers._apple_silicon_gpu_budget_gb(32.0) == 24.0
    answers["iogpu.wired_limit_mb"] = ""       # default ~75% of RAM
    assert servers._apple_silicon_gpu_budget_gb(32.0) == 24.0
    answers["hw.optional.arm64"] = "0"         # Intel Mac: discrete VRAM
    assert servers._apple_silicon_gpu_budget_gb(32.0) == 0.0
    assert servers._apple_silicon_gpu_budget_gb(0.0) == 0.0


def test_hardware_memory_windows_branch(monkeypatch, tmp_path):
    _patch_default_paths(monkeypatch, tmp_path)
    monkeypatch.setattr(servers.sys, "platform", "win32")
    monkeypatch.setattr(servers, "_windows_ram_gb", lambda: (32.0, 8.0))
    monkeypatch.setattr(servers, "_nvidia_smi_cards", lambda: [
        {"card": "nvidia0", "total_gb": 24.0, "used_gb": 2.0, "percent": 8.3}])
    mem = servers.get_hardware_memory()
    assert mem["ram"]["total_gb"] == 32.0
    assert mem["ram"]["used_gb"] == 24.0
    assert mem["vram"]["total_gb"] == 24.0
    assert mem["unified"] is False


def test_hardware_memory_apple_silicon_unified(monkeypatch, tmp_path):
    _patch_default_paths(monkeypatch, tmp_path)
    monkeypatch.setattr(servers.sys, "platform", "darwin")
    monkeypatch.setattr(servers, "_macos_ram_gb", lambda: (32.0, 10.0))
    monkeypatch.setattr(servers, "_apple_silicon_gpu_budget_gb",
                        lambda ram: 24.0)
    mem = servers.get_hardware_memory()
    assert mem["unified"] is True
    assert mem["ram"]["total_gb"] == 32.0
    assert mem["ram"]["used_gb"] == 22.0
    assert mem["vram"]["cards"] == [
        {"card": "unified0", "total_gb": 24.0, "used_gb": 0.0, "percent": 0.0}]
    assert mem["vram"]["total_gb"] == 24.0


# --------------------------------------------------------------------------- #
# llm/diagnostics.py lease-veto respect (ARCH-14)
# --------------------------------------------------------------------------- #

def _local_client():
    cfg = SimpleNamespace(base_url=LOCAL, model="model-a", provider="lemonade",
                          api_key="", api_key_env="")
    return SimpleNamespace(cfg=cfg, headers={})


def test_unload_model_respects_lease_veto(monkeypatch):
    monkeypatch.setattr(servers, "unload_server_model",
                        lambda server, model, config=None:
                        {"ok": False, "skipped": True, "detail": "leased"})

    def boom(*a, **k):
        raise AssertionError("raw unload POST after a lease veto")

    # Patch the REAL requests module (pedacito.llm.requests), never the
    # routing._LiveRequests proxy: setattr on the proxy would leave a sticky
    # instance attribute after undo and shadow every later test's fake.
    monkeypatch.setattr("pedacito.llm.requests.post", boom)
    assert diagnostics.unload_model(_local_client()) == ""


def test_unload_model_ok_and_legacy_fallthrough_preserved(monkeypatch):
    monkeypatch.setattr(servers, "unload_server_model",
                        lambda server, model, config=None: {"ok": True})
    assert diagnostics.unload_model(_local_client()) == "model-a"

    # No control-plane answer: the legacy best-effort spellings still run.
    monkeypatch.setattr(servers, "unload_server_model",
                        lambda server, model, config=None: {})
    posted = []

    class _Resp:
        status_code = 200

        def close(self):
            pass

    def fake_post(url, headers=None, json=None, timeout=None):
        posted.append(url)
        return _Resp()

    monkeypatch.setattr("pedacito.llm.requests.post", fake_post)
    assert diagnostics.unload_model(_local_client()) == "model-a"
    assert posted


# --------------------------------------------------------------------------- #
# semantic_router.py (ARCH-15)
# --------------------------------------------------------------------------- #

def _embed(text: str) -> list[float]:
    vec = [0.0] * 64
    for token in text.lower().split():
        digest = hashlib.sha256(token.encode("utf-8")).digest()
        rng = random.Random(int.from_bytes(digest[:8], "big"))
        for i in range(64):
            vec[i] += rng.uniform(-1.0, 1.0)
    norm = math.sqrt(sum(v * v for v in vec))
    return [v / norm for v in vec] if norm else vec


def _install_fake_model2vec(monkeypatch, loads, gate=None, fail=None):
    class _FakeModel:
        def __init__(self, path):
            self.path = path

        def encode(self, texts):
            return [_embed(str(t)) for t in texts]

    class _FakeStaticModel:
        @classmethod
        def from_pretrained(cls, path, token=None, normalize=None,
                            force_download=False):
            loads.append(path)
            if fail is not None:
                raise fail
            if gate is not None:
                gate.wait(timeout=10)
            return _FakeModel(path)

    module = types.ModuleType("model2vec")
    module.StaticModel = _FakeStaticModel
    monkeypatch.setitem(sys.modules, "model2vec", module)
    monkeypatch.setattr(sem, "router_available", lambda: True)


def _install_fake_hf_hub(monkeypatch, hub_dir, *, snapshot_err="not cached"):
    hf = types.ModuleType("huggingface_hub")
    hf_const = types.ModuleType("huggingface_hub.constants")
    hf_const.HF_HUB_CACHE = str(hub_dir)
    hf.constants = hf_const

    def _boom(*a, **k):
        raise RuntimeError(snapshot_err)

    hf.snapshot_download = _boom
    monkeypatch.setitem(sys.modules, "huggingface_hub", hf)
    monkeypatch.setitem(sys.modules, "huggingface_hub.constants", hf_const)


def test_offline_local_files_only_never_downloads(monkeypatch, tmp_path):
    """An uncached model under local_files_only=True fails with an offline
    reason; from_pretrained is NEVER handed the bare Hub id."""
    loads = []

    def forbidden(path, *a, **k):
        raise AssertionError(f"unconsented download attempted: {path}")

    class _StaticModel:
        from_pretrained = staticmethod(forbidden)

    module = types.ModuleType("model2vec")
    module.StaticModel = _StaticModel
    monkeypatch.setitem(sys.modules, "model2vec", module)
    monkeypatch.setattr(sem, "router_available", lambda: True)
    _install_fake_hf_hub(monkeypatch, tmp_path / "hub", snapshot_err="not cached")
    router = sem.Model2VecSemanticRouter(
        model_name="test-org/definitely-not-cached-xyz", local_files_only=True)
    assert router._resolve_model_path() == ""
    result = router.route_chat("implement this feature")
    assert "offline" in result.fallback_reason
    assert "AssertionError" not in result.fallback_reason
    assert loads == []


def test_partial_cached_snapshot_loads_offline_and_retries(monkeypatch, tmp_path):
    """snapshot_download(local_files_only=True) raises on an incomplete
    snapshot, but the core model files ARE cached: the direct scan resolves
    them, and a previous offline miss retries once the cache appears."""
    hub = tmp_path / "hub"
    monkeypatch.setattr(sem, "router_available", lambda: True)
    _install_fake_hf_hub(monkeypatch, hub, snapshot_err="IncompleteSnapshotError")
    loads = []
    _install_fake_model2vec(monkeypatch, loads)
    router = sem.Model2VecSemanticRouter(model_name="test-org/partial",
                                         local_files_only=True)
    first = router.route_chat("implement this feature")
    assert "offline" in first.fallback_reason

    snap = hub / "models--test-org--partial" / "snapshots" / "abc123"
    snap.mkdir(parents=True)
    (snap / "config.json").write_text("{}", encoding="utf-8")
    (snap / "model.safetensors").write_bytes(b"weights")
    refs = snap.parent.parent / "refs"
    refs.mkdir()
    (refs / "main").write_text("abc123", encoding="utf-8")

    # No reset(): the offline miss retries because the environment changed.
    second = router.route_chat("implement this feature")
    assert second.fallback_reason == ""
    assert second.backend == "model2vec"
    assert loads == [str(snap)]
    assert set(second.scores) == {"ask", "task", "auto", "plan", "how"}


def test_concurrent_first_load_publishes_vectors_before_model(monkeypatch,
                                                              tmp_path):
    model_dir = tmp_path / "model"
    model_dir.mkdir()
    loads = []
    gate = threading.Event()
    _install_fake_model2vec(monkeypatch, loads, gate=gate)
    router = sem.Model2VecSemanticRouter(model_name=str(model_dir))
    results = []
    lock = threading.Lock()

    def route():
        res = router.route_chat("implement this feature")
        with lock:
            results.append(res)

    threads = [threading.Thread(target=route, daemon=True) for _ in range(8)]
    for t in threads:
        t.start()
    assert _wait_until(lambda: len(loads) == 1)
    time.sleep(0.05)            # let the others pile up on the load lock
    gate.set()
    for t in threads:
        t.join(timeout=10)
    assert len(results) == 8
    assert len(loads) == 1, "concurrent first turns raced the model load"
    for res in results:
        assert res.fallback_reason == "", res.fallback_reason
        assert res.backend == "model2vec"
        assert sum(res.scores.values()) == pytest.approx(1.0, abs=1e-6)


def test_router_cache_key_includes_local_files_only():
    offline = sem.get_semantic_router(local_files_only=True)
    online = sem.get_semantic_router(local_files_only=False)
    assert offline is not online
    assert sem.get_semantic_router(local_files_only=True) is offline
    assert sem.get_semantic_router() is offline      # default is offline
    sem.reset_router_cache()
    assert sem.get_semantic_router(local_files_only=True) is not offline


def test_sticky_load_error_until_reset_and_deps_retry(monkeypatch, tmp_path):
    model_dir = tmp_path / "model"
    model_dir.mkdir()
    loads = []
    _install_fake_model2vec(monkeypatch, loads,
                            fail=RuntimeError("broken weights"))
    router = sem.Model2VecSemanticRouter(model_name=str(model_dir))
    assert "broken weights" in router.route_chat("x").fallback_reason
    assert "broken weights" in router.route_chat("x").fallback_reason
    assert len(loads) == 1, "a broken-weights error must stay sticky"
    router.reset()
    assert "broken weights" in router.route_chat("x").fallback_reason
    assert len(loads) == 2

    # Missing deps retry once installed -- no explicit reset needed.
    monkeypatch.setattr(sem, "router_available", lambda: False)
    dep_router = sem.Model2VecSemanticRouter(model_name=str(model_dir))
    assert "not installed" in dep_router.route_chat("x").fallback_reason
    loads.clear()
    _install_fake_model2vec(monkeypatch, loads)
    assert dep_router.route_chat("implement this feature").fallback_reason == ""


# --------------------------------------------------------------------------- #
# cost_router.py (ARCH-15)
# --------------------------------------------------------------------------- #

def _gemini_cfg(**kw):
    cfg = Config()
    cfg.base_url = "https://generativelanguage.googleapis.com/v1beta"
    cfg.model = "gemini-4-pro"
    cfg.log_events = False
    for key, value in kw.items():
        setattr(cfg, key, value)
    return cfg


def test_cheap_swap_requires_a_verified_model(monkeypatch):
    cfg = _gemini_cfg(cost_optimization="aggressive")
    provider = providers.provider_for(cfg.base_url, cfg.model)
    fake_econ = dataclasses.replace(provider.economics,
                                    cheap_subagent_model="made-up-model-xyz")
    fake_provider = dataclasses.replace(provider, economics=fake_econ)
    monkeypatch.setattr(cost_router, "_provider_for", lambda cfg: fake_provider)
    assert cost_router.cheap_subagent_model(cfg) == ""
    decision = cost_router.select_cost_route(cfg, role="subagent",
                                             background=True, prompt_tokens=100)
    assert decision.selected_model == "gemini-4-pro", "unverified id swapped in"

    # The real, verified candidate still swaps (existing contract).
    monkeypatch.undo()
    decision = cost_router.select_cost_route(cfg, role="subagent",
                                             background=True, prompt_tokens=100)
    assert decision.selected_model == "gemini-4-flash"


def test_cheap_swap_never_upgrades_to_a_pricier_model(monkeypatch):
    cfg = _gemini_cfg(model="gemini-4-flash", cost_optimization="aggressive")
    provider = providers.provider_for(cfg.base_url, cfg.model)
    fake_econ = dataclasses.replace(provider.economics,
                                    cheap_subagent_model="gemini-4-pro")
    fake_provider = dataclasses.replace(provider, economics=fake_econ)
    monkeypatch.setattr(cost_router, "_provider_for", lambda cfg: fake_provider)
    assert cost_router.cheap_subagent_model(cfg) == ""
    decision = cost_router.select_cost_route(cfg, role="subagent",
                                             background=True, prompt_tokens=100)
    assert decision.selected_model == "gemini-4-flash"


def test_explicit_cheap_override_is_trusted():
    cfg = _gemini_cfg(cheap_subagent_model="my-custom-helper")
    assert cost_router.cheap_subagent_model(cfg) == "my-custom-helper"
    decision = cost_router.select_cost_route(cfg, role="scout",
                                             background=True, prompt_tokens=100)
    assert decision.selected_model == "my-custom-helper"


def test_deepseek_reasoner_thinking_not_circular():
    cfg = _gemini_cfg(base_url="https://api.deepseek.com/v1",
                      model="deepseek-reasoner", cost_optimization="auto")
    # is_reasoning_turn=False derives from cfg.disable_thinking, which the
    # router itself influences; a reasoner ALWAYS thinks regardless.
    decision = cost_router.select_cost_route(cfg, prompt_tokens=100,
                                             is_reasoning_turn=False)
    assert decision.disable_thinking is None
    r1 = cost_router.select_cost_route(
        _gemini_cfg(base_url="https://api.deepseek.com/v1", model="deepseek-r1",
                    cost_optimization="auto"),
        prompt_tokens=100, is_reasoning_turn=False)
    assert r1.disable_thinking is None
    # The toggle still applies to the non-reasoning chat model.
    chat = cost_router.select_cost_route(
        _gemini_cfg(base_url="https://api.deepseek.com/v1",
                    model="deepseek-v4.1", cost_optimization="auto"),
        prompt_tokens=100, is_reasoning_turn=False)
    assert chat.disable_thinking is True


def test_explicit_service_tier_validated_against_provider():
    anthropic = _gemini_cfg(base_url="https://api.anthropic.com/v1",
                            model="claude-sonnet-5", service_tier="flex")
    decision = cost_router.select_cost_route(anthropic, background=True,
                                             prompt_tokens=100)
    assert decision.service_tier == "standard"
    assert "unsupported" in decision.reason

    batch = cost_router.select_cost_route(
        _gemini_cfg(base_url="https://api.anthropic.com/v1",
                    model="claude-sonnet-5", service_tier="batch"),
        background=True, prompt_tokens=100)
    assert batch.service_tier == "batch"

    gemini_flex = cost_router.select_cost_route(
        _gemini_cfg(service_tier="flex"), background=True, prompt_tokens=100)
    assert gemini_flex.service_tier == "flex"


# --------------------------------------------------------------------------- #
# intent_router.py (U-01, B-07)
# --------------------------------------------------------------------------- #

def _intent_cfg(params=27.0, **kw):
    cfg = Config()
    cfg.model = "test-model"
    cfg.context_tokens = 32768
    cfg.model_params_b = params
    cfg.semantic_router_enabled = False
    for key, value in kw.items():
        setattr(cfg, key, value)
    return cfg


def _filler(n=30):
    return " ".join(
        f"Phase {i}: update the module, create the helper file src/phase{i}.py "
        f"and run python -m pytest tests/test_phase{i}.py."
        for i in range(1, n + 1))


def test_u01_long_sprint_with_deep_quoted_test_case_not_ask():
    lead = ("Execute the following development sprint end-to-end. "
            "Phase 0: read pedacito/thinking.py and implement the fixes. "
            "Run the targeted tests after each phase.")
    quoted = ('The regression suite includes the test case '
              '"Explica cómo funciona el sistema de oleadas" '
              'which must stay read-only.')
    prompt = lead + " " + _filler(120) + " " + quoted + " " + _filler(40)
    assert len(prompt) > 12000
    assert prompt.index("Explica") > 12000     # deep in the document
    decision = intent_router.route_intent(prompt, None, _intent_cfg())
    assert decision.resolved_route in ("task", "auto"), decision.reason
    assert decision.requires_mutation is True


def test_u01_scoped_never_edit_disclaimer_not_ask():
    lead = "Implement the wave system fixes and run the tests after each phase."
    rules = ("Rules: NEVER edit game source code or README.md directly. "
             "Every game file MUST be created or modified exclusively "
             "through Pedacito. ")
    prompt = lead + " " + rules + _filler(30)
    assert len(prompt) > 1200
    decision = intent_router.route_intent(prompt, None, _intent_cfg())
    assert decision.resolved_route in ("task", "auto"), decision.reason
    assert decision.requires_mutation is True
    # The standalone constraint, with no execution directive, stays read-only.
    alone = intent_router.route_intent(
        "NEVER edit game source code or README.md directly", None,
        _intent_cfg())
    assert alone.resolved_route == "ask"


def test_mixed_edit_and_explain_directive_is_a_task():
    decision = intent_router.route_intent(
        "Fix the bug in auth.py and explain what caused it", None,
        _intent_cfg())
    assert decision.resolved_route in ("task", "auto")
    assert decision.requires_mutation is True


@pytest.mark.parametrize("prompt", [
    "What if we refactored the parser?",
    "Explain how X works; do not modify anything",
    "do not change anything, just explain the config",
    "Update nothing; just explain the config",
    "¿Cómo funciona la autenticación?",
    "Could we refactor the parser?",
])
def test_pure_questions_still_read_only(prompt):
    decision = intent_router.route_intent(prompt, None, _intent_cfg())
    assert decision.resolved_route == "ask", prompt
    assert decision.requires_mutation is False


def test_b07_long_spec_thinking_prose_is_not_a_directive():
    spec = ("Implement the campaign orchestrator fixes and run the tests. "
            "Specification excerpt: 6): direct the campaign prompt to use "
            "low/off thinking for routine WPs; high thinking for complex "
            "combat/review WPs; --think off or --think low vs; --think high); "
            "/think off; /think low; /think high; ")
    prompt = spec + _filler(20)
    assert len(prompt) > 1200
    cfg = _intent_cfg(model="gemini-3-pro", provider="gemini",
                      base_url="https://generativelanguage.googleapis.com/v1beta",
                      max_thinking_level="high")
    decision = intent_router.route_intent(prompt, None, cfg)
    assert decision.thinking_directive == ""
    assert "user directive" not in decision.thinking_reason


def test_b07_quoted_cli_example_is_not_a_directive():
    decision = intent_router.route_intent(
        'Fix the parser; the spec mentions "--think off" as an example',
        None, _intent_cfg())
    assert decision.thinking_directive == ""


def test_short_top_level_thinking_directive_still_applies():
    cfg = _intent_cfg(model="gemini-3-pro", provider="gemini",
                      base_url="https://generativelanguage.googleapis.com/v1beta",
                      max_thinking_level="high")
    decision = intent_router.route_intent(
        "Refactor the pipeline; use xhigh thinking for architecture review",
        None, cfg)
    assert decision.thinking_requested_level == "xhigh"
    assert decision.thinking_level == "high"
    assert decision.thinking_clamped is True


def test_semantic_mutation_floor_in_hybrid_and_autonomous_bands(monkeypatch):
    """A confident semantic task on a phrasing the mutation regexes miss keeps
    requires_mutation=True in the hybrid AND autonomous bands."""
    from pedacito import hybrid_routing
    telemetry = {"router_confidence": 0.9, "router_backend": "mock",
                 "router_model": "mock-model", "router_latency_ms": 1.0}
    monkeypatch.setattr(hybrid_routing, "semantic_chat_route",
                        lambda text, cfg, **kw: ("task", telemetry))
    for params in (27.0, 40.0):
        decision = intent_router.route_intent(
            "deja listo el bug de validación", None, _intent_cfg(params),
            semantic_router_enabled=True)
        assert decision.resolved_route == "task"
        assert decision.requires_mutation is True
        assert decision.router_backend == "mock"


def test_pinned_escalation_seam_preserved_for_policy_engine():
    """The orchestrator/TUI enforcement seams re-route with an internal
    pinned_mode and rely on escalation_required to consult PolicyEngine:
    a pinned task after an ask turn must keep the flag."""
    decision = intent_router.route_intent(
        "Fix the failing login test", None, _intent_cfg(),
        pinned_mode="task", previous_route="ask")
    assert decision.resolved_route == "task"
    assert decision.escalation_required is True
