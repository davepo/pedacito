"""WP-9109 / Task 9C — verified handoff & swap helper, hybrid ordering and
LH2 residency-changing entry points (M9 / LH2 / W096).

Hermetic deterministic coverage of the new unified swap surface:

* ``roles.swap_client`` — same-server verified unload -> load, cross-server
  single-GPU eviction, same-model no-swap, ``max_concurrency=1`` handoff
  without self-wait, ``suspend_for_handoff``/``eviction_guard`` coordination,
  failed child load (reload parent), failed parent reload (preserve child +
  retry alone), and ``cancel_event`` mid-swap leaking zero leases.
* ``llm.diagnostics.verified_unload_model`` — adapter verification that VRAM
  actually freed (never trust an HTTP 200) + ``invalidate_readiness``.
* ``roles.rewind_after_image`` — W096: unload diffusion weights and re-warm
  the chat LLM after local image generation.
* ``loop.planner`` — Hybrid Stage 1 runs ``_evict_before_architect`` BEFORE
  ``_architect_client``'s warmup.
* ``gui.jobs`` — ``run_auto``/``run_explain`` reserve the lease BEFORE
  eviction; ``run_calibrate_all`` owner-authorized unload-before-release and
  reloads the saved calibration into the active config.

Everything is hermetic: no network, no real server, no GPU.
"""
from __future__ import annotations

import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import leases, roles, servers  # noqa: E402
from pedacito.llm import diagnostics  # noqa: E402
from pedacito.llm.errors import CancelledError, LLMError  # noqa: E402
from pedacito.loop import planner  # noqa: E402

LOCAL = "http://127.0.0.1:1234/v1"
OTHER = "http://127.0.0.1:8000/v1"
HOSTED = "https://api.openai.com/v1"


@pytest.fixture(autouse=True)
def _isolate_singletons():
    leases.reset_default_lease_manager()
    yield
    leases.reset_default_lease_manager()


def _client(url, model, **kw):
    """A duck-typed LLM client whose warmup is recorded (no network)."""
    warmups: list[str] = []
    cfg = SimpleNamespace(base_url=url, model=model, provider="",
                          api_key="", api_key_env="", **kw)

    def warmup():
        warmups.append(model)

    return SimpleNamespace(cfg=cfg, headers={}, warmup=warmup, warmups=warmups)


def _cfg(url, model, **kw):
    return SimpleNamespace(base_url=url, model=model, provider="",
                           api_key="", api_key_env="", **kw)


# --------------------------------------------------------------------------- #
# verified_unload_model (adapter verification + invalidate_readiness)
# --------------------------------------------------------------------------- #

def test_verified_unload_verifies_residency_and_invalidates(monkeypatch):
    client = _client(LOCAL, "qwen27b")
    unloaded = []
    monkeypatch.setattr("pedacito.llm.unload_model",
                        lambda c: (unloaded.append(c.cfg.model) or c.cfg.model))
    invalidated = []
    monkeypatch.setattr("pedacito.llm.transports.local.invalidate_readiness",
                        lambda url, model=None, reason="": (
                            invalidated.append((url, model, reason)) or 0))
    res = diagnostics.verified_unload_model(
        client, verify_eviction=lambda u, m: True, reason="model_swap")
    assert res["ok"] is True
    assert res["unloaded"] is True
    assert unloaded == ["qwen27b"]
    assert (LOCAL, "qwen27b", "model_swap") in invalidated


def test_verified_unload_never_trusts_http_200(monkeypatch):
    """HTTP 200 from the unload endpoint is NOT proof VRAM was freed."""
    client = _client(LOCAL, "qwen27b")
    monkeypatch.setattr("pedacito.llm.unload_model",
                        lambda c: c.cfg.model)  # "acknowledged"
    invalidated = []
    monkeypatch.setattr("pedacito.llm.transports.local.invalidate_readiness",
                        lambda url, model=None, reason="": (
                            invalidated.append(model) or 0))
    res = diagnostics.verified_unload_model(
        client, verify_eviction=lambda u, m: False)  # still resident
    assert res["ok"] is False
    assert res["verified"] is False
    assert invalidated == [], "readiness must not be invalidated on an unconfirmed unload"


def test_verified_unload_skips_hosted_and_missing_model():
    hosted = _client(HOSTED, "gpt-x")
    assert diagnostics.verified_unload_model(hosted)["skipped"] is True
    assert diagnostics.verified_unload_model(hosted)["unloaded"] is False
    empty = _client(LOCAL, "")
    assert diagnostics.verified_unload_model(empty)["skipped"] is True


def test_verified_unload_respects_veto(monkeypatch):
    """A lease veto (skipped) returns ok=False without touching readiness."""
    client = _client(LOCAL, "qwen27b")
    monkeypatch.setattr("pedacito.llm.unload_model", lambda c: "")
    res = diagnostics.verified_unload_model(client)
    assert res["ok"] is False
    assert res["skipped"] is True


# --------------------------------------------------------------------------- #
# roles.swap_client — same-server / cross-server / no-swap
# --------------------------------------------------------------------------- #

def test_swap_client_same_server_verified_unload_then_load(monkeypatch):
    mgr = leases.ModelLeaseManager()
    parent = _client(LOCAL, "qwen27b")
    child_cfg = _cfg(LOCAL, "qwen9b")
    unloaded = []
    monkeypatch.setattr("pedacito.llm.unload_model",
                        lambda c: (unloaded.append(c.cfg.model) or c.cfg.model))
    invalidated = []
    monkeypatch.setattr("pedacito.llm.transports.local.invalidate_readiness",
                        lambda url, model=None, reason="": (
                            invalidated.append((url, model)) or 0))

    def child_loader():
        return _client(LOCAL, "qwen9b")

    res = roles.swap_client(SimpleNamespace(), parent, child_cfg,
                            child_loader=child_loader, mgr=mgr,
                            verify_eviction=lambda u, m: True)
    assert res["ok"] is True
    assert res["same_server"] is True and res["cross_server"] is False
    assert res["unloaded"] == "qwen27b"
    assert res["client"].cfg.model == "qwen9b"
    assert unloaded == ["qwen27b"]
    assert (LOCAL, "qwen27b") in invalidated


def test_swap_client_cross_server_single_gpu_evicts(monkeypatch):
    mgr = leases.ModelLeaseManager()          # single_gpu_pool=True
    parent = _client(LOCAL, "qwen27b")
    child_cfg = _cfg(OTHER, "qwen9b")
    evicted = []
    monkeypatch.setattr(servers, "evict_other_local_servers",
                        lambda url, cfg: (
                            evicted.append(url) or
                            {"ok": True,
                             "evicted": [{"ok": True, "base_url": LOCAL,
                                          "model": "qwen27b"}]}))
    invalidated = []
    monkeypatch.setattr("pedacito.llm.transports.local.invalidate_readiness",
                        lambda url, model=None, reason="": (
                            invalidated.append((url, model)) or 0))

    def child_loader():
        return _client(OTHER, "qwen9b")

    res = roles.swap_client(SimpleNamespace(), parent, child_cfg,
                            child_loader=child_loader, mgr=mgr)
    assert res["ok"] is True
    assert res["cross_server"] is True
    assert evicted == [OTHER]
    assert (LOCAL, "qwen27b") in invalidated


def test_swap_client_skips_unload_for_independent_pools(monkeypatch):
    """single_gpu_pool=False with different servers: no unload, just load."""
    mgr = leases.ModelLeaseManager(single_gpu_pool=False)
    parent = _client(LOCAL, "qwen27b")
    child_cfg = _cfg(OTHER, "qwen9b")
    unloaded = []
    monkeypatch.setattr("pedacito.llm.unload_model",
                        lambda c: (unloaded.append(c.cfg.model) or c.cfg.model))

    def child_loader():
        return _client(OTHER, "qwen9b")

    res = roles.swap_client(SimpleNamespace(), parent, child_cfg,
                            child_loader=child_loader, mgr=mgr)
    assert res["ok"] is True
    assert res["skipped"] is True
    assert unloaded == [], "independent pools must not unload"


def test_swap_client_skips_unload_for_hosted_child(monkeypatch):
    mgr = leases.ModelLeaseManager()
    parent = _client(LOCAL, "qwen27b")
    child_cfg = _cfg(HOSTED, "gpt-x")
    unloaded = []
    monkeypatch.setattr("pedacito.llm.unload_model",
                        lambda c: (unloaded.append(c.cfg.model) or c.cfg.model))

    def child_loader():
        return _client(HOSTED, "gpt-x")

    res = roles.swap_client(SimpleNamespace(), parent, child_cfg,
                            child_loader=child_loader, mgr=mgr)
    assert res["ok"] is True
    assert res["skipped"] is True
    assert unloaded == [], "hosted child must never touch the local GPU pool"


def test_swap_client_same_model_no_swap(monkeypatch):
    mgr = leases.ModelLeaseManager()
    parent = _client(LOCAL, "qwen9b")
    child_cfg = _cfg(LOCAL, "qwen9b")
    unloaded = []
    monkeypatch.setattr("pedacito.llm.unload_model",
                        lambda c: (unloaded.append(c.cfg.model) or c.cfg.model))
    res = roles.swap_client(SimpleNamespace(), parent, child_cfg,
                            child_loader=lambda: _client(LOCAL, "qwen9b"),
                            mgr=mgr)
    assert res["ok"] is True
    assert res["skipped"] is True
    assert res["client"] is parent
    assert unloaded == []


def test_swap_client_parent_lease_handoff_no_self_wait(monkeypatch):
    mgr = leases.ModelLeaseManager()
    cfg = SimpleNamespace(max_concurrency=1)
    parent_lease = mgr.acquire("parent", LOCAL, "qwen27b", cfg=cfg)
    parent = _client(LOCAL, "qwen27b")
    child_cfg = _cfg(LOCAL, "qwen9b")
    monkeypatch.setattr("pedacito.llm.unload_model", lambda c: c.cfg.model)

    def child_loader():
        return _client(LOCAL, "qwen9b")

    res = roles.swap_client(cfg, parent, child_cfg, child_loader=child_loader,
                            parent_lease=parent_lease, mgr=mgr,
                            verify_eviction=lambda u, m: True,
                            session_id="child")
    assert res["ok"] is True
    assert res["ticket"] is not None
    assert res["child_lease"] is not None
    assert res["child_lease"].key.model_id == "qwen9b"
    # Clean up: release child, resume parent.
    res["child_lease"].release()
    parent2 = res["ticket"].resume_parent()
    assert parent2.key.model_id == "qwen27b"
    parent2.release()
    assert mgr.snapshot()["active_leases"] == []


# --------------------------------------------------------------------------- #
# roles.swap_client — fault injection
# --------------------------------------------------------------------------- #

def test_swap_client_failed_child_load_reloads_parent(monkeypatch):
    mgr = leases.ModelLeaseManager()
    parent = _client(LOCAL, "qwen27b")
    child_cfg = _cfg(LOCAL, "qwen9b")
    monkeypatch.setattr("pedacito.llm.unload_model", lambda c: c.cfg.model)
    reloaded = []

    def parent_loader():
        reloaded.append("parent")

    def child_loader():
        raise LLMError("child load failed (OOM)")

    res = roles.swap_client(SimpleNamespace(), parent, child_cfg,
                            child_loader=child_loader, parent_loader=parent_loader,
                            mgr=mgr, verify_eviction=lambda u, m: True)
    assert res["ok"] is False
    assert res["reloaded_parent"] is True
    assert res["parent_reload_ok"] is True
    assert reloaded == ["parent"]
    assert "child load failed" in res["error"]


def test_swap_client_unload_veto_reloads_parent(monkeypatch):
    mgr = leases.ModelLeaseManager()
    parent = _client(LOCAL, "qwen27b")
    child_cfg = _cfg(LOCAL, "qwen9b")
    monkeypatch.setattr("pedacito.llm.unload_model", lambda c: "")
    reloaded = []
    res = roles.swap_client(
        SimpleNamespace(), parent, child_cfg,
        child_loader=lambda: _client(LOCAL, "qwen9b"),
        parent_loader=lambda: reloaded.append("parent"), mgr=mgr)
    assert res["ok"] is False
    assert res["reloaded_parent"] is True
    assert reloaded == ["parent"]


def test_swap_client_failed_child_load_resumes_parent_lease_before_reload(monkeypatch):
    """Child OOM must resume (reclaim) the parent's lease BEFORE reloading it,
    so the reloaded parent is never left unleased (active_leases == 0)."""
    mgr = leases.ModelLeaseManager()
    cfg = SimpleNamespace(max_concurrency=1)
    parent_lease = mgr.acquire("parent", LOCAL, "qwen27b", cfg=cfg)
    parent = _client(LOCAL, "qwen27b")
    child_cfg = _cfg(LOCAL, "qwen9b")
    monkeypatch.setattr("pedacito.llm.unload_model", lambda c: c.cfg.model)
    reloaded = []

    def parent_loader():
        reloaded.append("parent")

    def child_loader():
        raise LLMError("child load failed (OOM)")

    res = roles.swap_client(cfg, parent, child_cfg,
                            child_loader=child_loader,
                            parent_loader=parent_loader,
                            parent_lease=parent_lease, mgr=mgr,
                            verify_eviction=lambda u, m: True)
    assert res["ok"] is False
    assert res["reloaded_parent"] is True
    assert reloaded == ["parent"]
    # The reloaded parent holds a fresh lease (resume_parent reclaimed it).
    assert res["parent_lease"] is not None
    assert res["parent_lease"].key.model_id == "qwen27b"
    snap = mgr.snapshot()
    assert snap["handoffs"] == []
    assert any(r["model_id"] == "qwen27b" for r in snap["active_leases"]), \
        "reloaded parent must still hold a lease (active_leases == 1)"
    res["parent_lease"].release()
    assert mgr.snapshot()["active_leases"] == []


def test_swap_client_cross_server_eviction_veto_aborts_child_load(monkeypatch):
    """A vetoed/skipped eviction on a conflicting local server must abort the
    child load and reload the parent cleanly, never load the child anyway."""
    mgr = leases.ModelLeaseManager()          # single_gpu_pool=True
    parent = _client(LOCAL, "qwen27b")
    child_cfg = _cfg(OTHER, "qwen9b")
    monkeypatch.setattr(servers, "evict_other_local_servers",
                        lambda url, cfg: {
                            "evicted": [],
                            "skipped": [{"model": "m27b", "reason": "vetoed"}],
                        })
    reloaded = []
    loaded = []

    def child_loader():
        loaded.append("child")
        return _client(OTHER, "qwen9b")

    res = roles.swap_client(SimpleNamespace(), parent, child_cfg,
                            child_loader=child_loader,
                            parent_loader=lambda: reloaded.append("parent"),
                            mgr=mgr)
    assert res["cross_server"] is True
    assert res["ok"] is False
    assert loaded == [], "child must NOT load over a vetoed eviction"
    assert res["reloaded_parent"] is True
    assert reloaded == ["parent"]


def test_swap_client_cancel_mid_swap_leaks_zero_leases(monkeypatch):
    mgr = leases.ModelLeaseManager()
    parent = _client(LOCAL, "qwen27b")
    child_cfg = _cfg(LOCAL, "qwen9b")
    parent_lease = mgr.acquire("parent", LOCAL, "qwen27b")
    monkeypatch.setattr("pedacito.llm.unload_model", lambda c: c.cfg.model)
    cancel = threading.Event()

    def verify(u, m):
        cancel.set()          # Stop lands between unload and child load
        return True

    def child_loader():
        raise AssertionError("child load attempted after cancel")

    with pytest.raises(CancelledError):
        roles.swap_client(SimpleNamespace(), parent, child_cfg,
                          child_loader=child_loader, parent_lease=parent_lease,
                          cancel_event=cancel, verify_eviction=verify, mgr=mgr)
    snap = mgr.snapshot()
    assert snap["handoffs"] == []
    assert snap["active_leases"] == []


def test_restore_worker_client_failed_reload_preserves_and_retries(monkeypatch):
    cfg = SimpleNamespace(_specialist_clients={},
                          _specialist_on_worker_server="spec")
    spec = _client(LOCAL, "qwen9b")
    cfg.__dict__["_specialist_clients"]["spec"] = spec
    worker = _client(LOCAL, "qwen27b")
    monkeypatch.setattr("pedacito.llm.unload_model", lambda c: c.cfg.model)

    def failing_warmup():
        raise RuntimeError("OOM on reload")

    worker.warmup = failing_warmup
    res = roles.restore_worker_client(cfg, worker)
    assert res["parent_reload_ok"] is False
    assert "OOM" in res["parent_reload_error"]
    assert res["retry"] == "retry_worker_reload"
    assert cfg.__dict__["_worker_reload_pending"] is True

    # Retry the reload alone; child results are already preserved.
    worker.warmup = lambda: None
    retry = roles.retry_worker_reload(cfg, worker)
    assert retry["ok"] is True
    assert "_worker_reload_pending" not in cfg.__dict__


def test_retry_worker_reload_never_cloud_fallback():
    cfg = SimpleNamespace(__dict__={})
    assert roles.retry_worker_reload(cfg, None)["ok"] is False


# --------------------------------------------------------------------------- #
# W096 — image generation: unload diffusion, re-warm chat LLM
# --------------------------------------------------------------------------- #

def test_rewind_after_image_unloads_diffusion_and_rewarms_chat(monkeypatch):
    image_cfg = _cfg(OTHER, "flux-schnell")
    chat_cfg = _cfg(LOCAL, "qwen27b")
    chat = _client(LOCAL, "qwen27b")
    unloaded = []
    monkeypatch.setattr("pedacito.llm.unload_model",
                        lambda c: (unloaded.append(c.cfg.model) or c.cfg.model))
    invalidated = []
    monkeypatch.setattr("pedacito.llm.transports.local.invalidate_readiness",
                        lambda url, model=None, reason="": (
                            invalidated.append((url, model)) or 0))
    res = roles.rewind_after_image(chat_cfg, image_cfg, chat_client=chat,
                                   verify_eviction=lambda u, m: True)
    assert res["ok"] is True
    assert res["rewarmed"] is True
    assert res["unloaded"] == "flux-schnell"
    assert unloaded == ["flux-schnell"]
    assert chat.warmups == ["qwen27b"]
    assert (OTHER, "flux-schnell") in invalidated


def test_rewind_after_image_skips_hosted():
    image_cfg = _cfg(HOSTED, "dall-e-3")
    chat_cfg = _cfg(LOCAL, "qwen27b")
    chat = _client(LOCAL, "qwen27b")
    res = roles.rewind_after_image(chat_cfg, image_cfg, chat_client=chat)
    assert res["ok"] is True
    assert res["unloaded"] == ""       # hosted image endpoint: nothing to unload
    assert res["rewarmed"] is True     # chat still re-warmed


# --------------------------------------------------------------------------- #
# Hybrid Stage 1 ordering (loop.planner)
# --------------------------------------------------------------------------- #

def test_hybrid_evict_runs_before_architect_warmup(monkeypatch):
    editor = _client(LOCAL, "qwen9b")
    events = []
    monkeypatch.setattr(planner, "_evict_before_architect",
                        lambda cfg, ed, ac: events.append("evict"))

    class FakeLLMClient:
        def __init__(self, cfg):
            self.cfg = cfg

        def check(self, warn=False):
            events.append("check")

        def warmup(self):
            events.append("warmup")

    monkeypatch.setattr("pedacito.llm.LLMClient", FakeLLMClient)
    monkeypatch.setattr("pedacito.roles.resolve_model_config",
                        lambda c, p, m: _cfg(LOCAL, "qwen27b"))
    cfg = SimpleNamespace(architect_provider="", architect_model="qwen27b",
                          auto_evict_servers=True, base_url=LOCAL, model="qwen9b")
    arch = planner._architect_client(cfg, editor)
    assert arch is not None
    assert events == ["evict", "check", "warmup"], events


def test_architect_client_cached_turn2_still_evicts_editor(monkeypatch):
    """Turn 2+ (cached architect client) must still evict the re-resident
    editor before re-running the architect (Hybrid single-GPU ordering)."""
    editor = _client(LOCAL, "qwen9b")
    events = []
    monkeypatch.setattr(planner, "_evict_before_architect",
                        lambda cfg, ed, ac: events.append("evict"))

    class FakeLLMClient:
        def __init__(self, cfg):
            self.cfg = cfg

        def check(self, warn=False):
            events.append("check")

        def warmup(self):
            events.append("warmup")

    monkeypatch.setattr("pedacito.llm.LLMClient", FakeLLMClient)
    monkeypatch.setattr("pedacito.roles.resolve_model_config",
                        lambda c, p, m: _cfg(LOCAL, "qwen27b"))
    cfg = SimpleNamespace(architect_provider="", architect_model="qwen27b",
                          auto_evict_servers=True, base_url=LOCAL, model="qwen9b")
    arch1 = planner._architect_client(cfg, editor)
    assert arch1 is not None
    assert events == ["evict", "check", "warmup"], events

    # Turn 2: the architect client is cached, but the editor is resident again.
    events.clear()
    arch2 = planner._architect_client(cfg, editor)
    assert arch2 is arch1
    assert events == ["evict", "warmup"], events


def test_evict_before_architect_same_server_unloads_editor(monkeypatch):
    editor = _client(LOCAL, "qwen27b")
    arch_cfg = _cfg(LOCAL, "qwen9b")
    unloaded = []
    monkeypatch.setattr("pedacito.llm.unload_model",
                        lambda c: (unloaded.append(c.cfg.model) or c.cfg.model))
    cfg = SimpleNamespace(auto_evict_servers=True)
    planner._evict_before_architect(cfg, editor, arch_cfg)
    assert unloaded == ["qwen27b"]


def test_evict_before_architect_cross_server_evicts(monkeypatch):
    editor = _client(LOCAL, "qwen27b")
    arch_cfg = _cfg(OTHER, "qwen9b")
    evicted = []
    monkeypatch.setattr(servers, "evict_other_local_servers",
                        lambda url, cfg: evicted.append(url) or {"ok": True})
    cfg = SimpleNamespace(auto_evict_servers=True)
    planner._evict_before_architect(cfg, editor, arch_cfg)
    assert evicted == ["http://127.0.0.1:8000"]


def test_evict_before_architect_skips_hosted(monkeypatch):
    editor = _client(LOCAL, "qwen27b")
    arch_cfg = _cfg(HOSTED, "gpt-x")
    unloaded = []
    monkeypatch.setattr("pedacito.llm.unload_model",
                        lambda c: (unloaded.append(c.cfg.model) or c.cfg.model))
    cfg = SimpleNamespace(auto_evict_servers=True)
    planner._evict_before_architect(cfg, editor, arch_cfg)
    assert unloaded == []


# --------------------------------------------------------------------------- #
# gui.jobs — LH2 lease-before-evict + run_calibrate_all
# --------------------------------------------------------------------------- #

def test_run_auto_reserves_lease_before_eviction(monkeypatch):
    """run_auto must acquire the lease BEFORE _evict_other_servers."""
    from pedacito.gui import jobs as gui_jobs
    order = []

    class FakeLease:
        def release(self):
            pass

    class FakeMgr:
        def acquire(self, *a, **k):
            order.append("acquire")
            return FakeLease()

    monkeypatch.setattr("pedacito.leases.default_lease_manager",
                        lambda: FakeMgr())
    monkeypatch.setattr(gui_jobs, "_evict_other_servers",
                        lambda cfg: order.append("evict"))
    # Source inspection: verify the acquire precedes the evict in the body.
    import inspect
    src = inspect.getsource(gui_jobs.run_auto)
    i_acquire = src.index("default_lease_manager().acquire")
    i_evict = src.index("_evict_other_servers(cfg)")
    assert i_acquire < i_evict


def test_run_explain_reserves_lease_before_eviction(monkeypatch):
    from pedacito.gui import jobs as gui_jobs
    import inspect
    src = inspect.getsource(gui_jobs.run_explain)
    i_acquire = src.index("default_lease_manager().acquire")
    i_evict = src.index("_evict_other_servers(p.cfg)")
    assert i_acquire < i_evict


def test_run_task_reserves_lease_before_eviction():
    from pedacito.gui import jobs as gui_jobs
    import inspect
    src = inspect.getsource(gui_jobs.run_task)
    i_acquire = src.index("default_lease_manager().acquire")
    i_evict = src.index("_evict_other_servers(cfg)")
    assert i_acquire < i_evict


def test_owner_exclusive_lease_never_self_vetoes():
    """A calibration owner holding an EXCLUSIVE lease can still unload its own
    model (can_evict is True) — the owner-authorized handoff never self-vetoes."""
    mgr = leases.ModelLeaseManager()
    lease = mgr.acquire("calibrate", LOCAL, "qwen9b", exclusive=True)
    assert mgr.can_evict(LOCAL, "qwen9b") is True
    with mgr.eviction_guard(leases.ModelKey(LOCAL, "qwen9b"),
                            owner_lease_id=lease.lease_id) as allowed:
        assert allowed is True
    lease.release()


def test_other_holder_non_exclusive_lease_vetoes_unload():
    """A different session's active (non-exclusive) lease blocks eviction."""
    mgr = leases.ModelLeaseManager()
    holder = mgr.acquire("session", LOCAL, "qwen9b")
    assert mgr.can_evict(LOCAL, "qwen9b") is False
    with mgr.eviction_guard(leases.ModelKey(LOCAL, "qwen9b")) as allowed:
        assert allowed is False
    holder.release()


def test_run_calibrate_all_owner_authorized_order_and_reload(monkeypatch, tmp_path):
    """run_calibrate_all: evict before warmup, unload before release, and
    re-apply the saved calibration to the active config (no restart)."""
    from pedacito import config as config_mod
    from pedacito import modelcard as mc
    from pedacito.gui import jobs as gui_jobs
    from pedacito.gui.core import STATE, Job

    monkeypatch.setattr(mc, "_path", lambda: tmp_path / "model_cards.json")
    events = []

    class FakeLease:
        def __init__(self, lease_id="lease_1"):
            self.lease_id = lease_id

        def release(self):
            events.append("release")

    class FakeMgr:
        single_gpu_pool = True

        def acquire(self, *a, **k):
            events.append("acquire")
            return FakeLease()

    monkeypatch.setattr("pedacito.leases.default_lease_manager", lambda: FakeMgr())
    monkeypatch.setattr("pedacito.servers.evict_other_local_servers",
                        lambda url, cfg: (events.append("evict")
                                          or {"ok": True, "evicted": []}))
    monkeypatch.setattr(diagnostics, "verified_unload_model",
                        lambda client, reason="", cancel_event=None: (
                            events.append("unload")
                            or {"ok": True, "model": client.cfg.model}))

    class FakeClient:
        def __init__(self, cfg):
            self.cfg = cfg
            self.cancel_event = None

        def check(self, warn=False):
            events.append("check")

        def warmup(self):
            events.append("warmup")

    monkeypatch.setattr(gui_jobs, "LLMClient", FakeClient)
    monkeypatch.setattr(mc, "calibrate",
                        lambda client, cfg, verbose=True, quick=False:
                        {"key": "k", "measured": {"overall": 0.9}})
    monkeypatch.setattr(mc, "save_card",
                        lambda card: (events.append("save")
                                      or tmp_path / "model_cards.json"))
    applied = []
    monkeypatch.setattr(mc, "apply", lambda cfg: applied.append(cfg))

    cfg = config_mod.Config()
    cfg.base_url = LOCAL
    cfg.model = "qwen9b"
    cfg.profiles = {"p1": {"base_url": LOCAL, "model": "qwen9b",
                           "provider": "lemonade"}}
    cfg.active_profile = "p1"
    monkeypatch.setattr(STATE, "root", tmp_path)
    monkeypatch.setattr(STATE, "cfg", cfg)
    monkeypatch.setattr(config_mod, "load", lambda **k: cfg)

    job = Job(1, "calibrate", "calibrate all")
    gui_jobs.run_calibrate_all(job, {"mode": "quick", "recalibrate": True})

    # Reserve -> evict -> warmup -> save -> unload -> release (never release first).
    assert events.index("acquire") < events.index("evict") < events.index("warmup")
    assert events.index("save") < events.index("unload") < events.index("release")
    # Saved calibration is re-applied to the active config in place.
    assert cfg in applied
