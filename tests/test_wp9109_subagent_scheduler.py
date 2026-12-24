"""WP-9109 / Task 9G — dependency-first + model-grouped subagent scheduler.

Hermetic, deterministic coverage of the overhauled
``pedacito.subagent`` scheduler:

* Exact single-GPU swap order (27B -> unload -> 9B batch -> unload -> 14B
  verifier -> unload -> reload 27B) with zero lease deadlocks/leaks.
* Dependency-first ordering: a verifier sees its ``general`` dependency's
  patch/test evidence (never stale parent HEAD), and a failed dependency blocks
  its dependent while a cleanly independent sibling continues (W064/W082).
* Hosted workers run concurrently on non-GPU threads while the local batch
  serializes (independent work survives a hosted 429 cooldown).
* ``cancel_child`` preserves the sibling result and accounts the cancelled
  child's usage (W083); a stale attempt can never satisfy a gate (W084).
* Durable completed-step resume (checkpoint) skips verified steps and pauses on
  an ambiguous in-flight restart.
* ``general`` worktree ``carry_over`` patch-back (W081 conflict, ``finally:``
  cleanup) and ``auto_route_allow_hosted=False`` hosted refusal.

No network, no real server, no GPU.
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import leases, roles, session_ctx, subagent, worktree  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.llm import diagnostics  # noqa: E402

LOCAL = "http://127.0.0.1:8080/v1"
HOSTED = "https://generativelanguage.googleapis.com/v1beta/openai"


@pytest.fixture(autouse=True)
def _isolate_singletons():
    leases.reset_default_lease_manager()
    subagent._active_schedulers.clear()
    yield
    leases.reset_default_lease_manager()
    subagent._active_schedulers.clear()


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #

def _client(url: str, model: str) -> SimpleNamespace:
    warmups: list[str] = []
    cfg = SimpleNamespace(base_url=url, model=model, provider="",
                          max_concurrency=1, price_input_per_mtok=0.0,
                          price_output_per_mtok=0.0, price_cached_per_mtok=0.0,
                          price_cache_write_per_mtok=0.0, max_output_tokens=700)

    def warmup():
        warmups.append(model)

    return SimpleNamespace(cfg=cfg, headers={}, warmup=warmup, warmups=warmups)


def _cfg(base_url: str = "", model: str = "", profiles: dict | None = None,
         **kw) -> SimpleNamespace:
    d = dict(base_url=base_url, model=model, provider="", profiles=profiles or {},
             roles={}, max_concurrency=1, price_input_per_mtok=0.0,
             price_output_per_mtok=0.0, price_cached_per_mtok=0.0,
             price_cache_write_per_mtok=0.0, max_output_tokens=700)
    d.update(kw)
    return SimpleNamespace(**d)


def _parent(root: Path, cfg, *, client=None, lease=None) -> session_ctx.SessionContext:
    ctx = session_ctx.SessionContext(root=root, cfg=cfg, mode="interactive")
    ctx.client = client
    ctx.model_lease = lease
    return ctx


def _patch_derive(monkeypatch, mapping: dict[str, dict]) -> None:
    """Resolve profile references through a tiny fake (no Config machinery)."""

    def _derive(cfg, profile, *, _policy_res=None):
        body = mapping.get(profile)
        if body is None:
            return None
        return SimpleNamespace(
            base_url=body.get("base_url", ""), model=body.get("model", profile),
            provider=body.get("provider", ""), max_output_tokens=700,
            price_input_per_mtok=0.0, price_output_per_mtok=0.0,
            price_cached_per_mtok=0.0, price_cache_write_per_mtok=0.0)

    monkeypatch.setattr(roles, "derive_config", _derive)


def _init_git(root: Path) -> Path:
    if not shutil.which("git"):
        pytest.skip("git is not installed")
    (root / "src").mkdir(parents=True, exist_ok=True)
    (root / "src" / "a.py").write_text("base\n", encoding="utf-8")
    env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
    for cmd in (["git", "init", "-q"],
                ["git", "config", "user.email", "t@example.com"],
                ["git", "config", "user.name", "t"],
                ["git", "add", "."],
                ["git", "commit", "-q", "-m", "init"]):
        subprocess.run(cmd, cwd=str(root), check=True, capture_output=True, env=env)
    return root


def _local_cfg(base_url=LOCAL, model="Qwen3-27B") -> Config:
    cfg = Config()
    cfg.base_url = base_url
    cfg.model = model
    cfg.profiles = {}
    cfg.roles = {}
    cfg.allow_write = True
    cfg.allow_subagents = True
    cfg.permission_mode = "workspace-write"
    return cfg


# --------------------------------------------------------------------------- #
# 1. exact single-GPU swap order (27B -> 9B batch -> 14B verifier -> 27B)
# --------------------------------------------------------------------------- #

def test_exact_swap_order_27b_9b_batch_14b_verifier_reload_27b(tmp_path, monkeypatch):
    mgr = leases.ModelLeaseManager()
    _patch_derive(monkeypatch, {
        "qwen9": {"base_url": LOCAL, "model": "Qwen3-9B"},
        "qwen14": {"base_url": LOCAL, "model": "Qwen3-14B"},
    })
    cfg = _cfg(LOCAL, "Qwen3-27B")
    parent = _parent(tmp_path / "proj", cfg,
                     client=_client(LOCAL, "Qwen3-27B"),
                     lease=mgr.acquire("parent", LOCAL, "Qwen3-27B", cfg=cfg))

    unloaded: list[str] = []
    monkeypatch.setattr(
        diagnostics, "verified_unload_model",
        lambda c, cancel_event=None, verify_eviction=None, reason="model_swap": (
            unloaded.append(c.cfg.model)
            or {"ok": True, "model": c.cfg.model, "unloaded": True,
                "verified": True, "skipped": False, "error": ""}))

    loaded: list[str] = []

    def client_factory(child_cfg, spec):
        loaded.append(child_cfg.model)
        return _client(child_cfg.base_url, child_cfg.model)

    def runner(ctx, spec, evidence=None):
        return subagent.SubagentOutcome(spec.role, ctx.session_id, True,
                                        f"{spec.role}:{spec.brief}", [])

    specs = [
        subagent.SubagentSpec("general", "edit a", ("src/a.py",), profile="qwen9"),
        subagent.SubagentSpec("general", "edit b", ("src/b.py",), profile="qwen9"),
        subagent.SubagentSpec("verifier", "verify", profile="qwen14",
                              depends_on=("1", "2")),
    ]
    sched = subagent.SubagentScheduler(
        parent, specs, runner=runner, client_factory=client_factory, mgr=mgr)
    result = sched.run()

    # 27B unloaded once, 9B unloaded once (after both batch children), 14B once.
    assert unloaded == ["Qwen3-27B", "Qwen3-9B", "Qwen3-14B"], unloaded
    # 9B loaded once (shared by the 2-child batch), 14B once; 27B reloaded once.
    assert loaded == ["Qwen3-9B", "Qwen3-14B"], loaded
    assert parent.client.warmups == ["Qwen3-27B"], parent.client.warmups
    assert all(o.ok for o in result.outcomes)
    assert result.outcomes[2].child_id == "3"

    # The parent's reserved lease was re-acquired; no lingering handoff.
    snap = mgr.snapshot()
    assert snap["handoffs"] == []
    assert len(snap["active_leases"]) == 1
    assert snap["active_leases"][0]["model_id"] == "Qwen3-27B"
    parent.model_lease.release()
    assert mgr.snapshot()["active_leases"] == []


# --------------------------------------------------------------------------- #
# 2. dependency-first ordering: verifier sees general evidence, not stale HEAD
# --------------------------------------------------------------------------- #

def test_dependency_first_verifier_sees_general_patch_evidence(tmp_path):
    root = _init_git(tmp_path / "proj")
    cfg = _local_cfg()
    cfg.model = ""          # no model -> every worker is "unresolved" (plain pool)
    cfg.base_url = ""
    parent = _parent(root, cfg)

    evidence_seen: list[tuple] = []
    order: list[str] = []

    def runner(ctx, spec, evidence=None):
        order.append(spec.child_id)
        if spec.role == "general":
            # The child edits src/a.py inside its isolated worktree.
            (ctx.root / "src" / "a.py").write_text("PAT = 42\n", encoding="utf-8")
            return subagent.SubagentOutcome("general", ctx.session_id, True,
                                            "edited a.py", [])
        if spec.role == "verifier":
            evidence_seen.append(evidence)
            # The verifier reads the PARENT (post patch-back), never stale HEAD.
            content = (parent.root / "src" / "a.py").read_text(encoding="utf-8")
            return subagent.SubagentOutcome("verifier", ctx.session_id, True,
                                            f"saw {content.strip()}", [])
        return subagent.SubagentOutcome("explore", ctx.session_id, True, "x", [])

    specs = [
        subagent.SubagentSpec("general", "edit", ("src/a.py",), child_id="g"),
        subagent.SubagentSpec("verifier", "verify", child_id="v",
                              depends_on=("g",)),
    ]
    outcomes = subagent.run_parallel_subagents(parent, specs, runner=runner)

    # Dependency order: general ran before verifier.
    assert order == ["g", "v"], order
    # The verifier received the general's outcome as evidence.
    assert evidence_seen and evidence_seen[0][0].child_id == "g"
    assert evidence_seen[0][0].files_touched == ("src/a.py",)
    # The verifier saw the patched parent, not stale HEAD (W064/W082).
    assert "PAT" in outcomes[1].digest


def test_failed_dependency_blocks_dependent_independent_continues(tmp_path):
    root = _init_git(tmp_path / "proj")
    cfg = _local_cfg()
    cfg.model = ""
    cfg.base_url = ""
    parent = _parent(root, cfg)
    order: list[str] = []

    def runner(ctx, spec, evidence=None):
        order.append(spec.child_id)
        if spec.child_id == "gfail":
            # A coding worker whose patch conflicts (out of scope) -> step fails.
            (ctx.root / "out.txt").write_text("x\n", encoding="utf-8")
            return subagent.SubagentOutcome("general", ctx.session_id, True,
                                            "edit", [])
        if spec.child_id == "v":
            return subagent.SubagentOutcome("verifier", ctx.session_id, True,
                                            "checked", [])
        return subagent.SubagentOutcome("explore", ctx.session_id, True,
                                        "independent", [])

    specs = [
        subagent.SubagentSpec("general", "edit", ("src/a.py",), child_id="gfail"),
        subagent.SubagentSpec("verifier", "verify", child_id="v",
                              depends_on=("gfail",)),
        subagent.SubagentSpec("explore", "independent", ("src/b.py",),
                              child_id="indep"),
    ]
    outcomes = subagent.run_parallel_subagents(parent, specs, runner=runner)

    # W082: the failed dependency blocked its dependent, but the cleanly
    # independent sibling still ran.
    assert "v" not in order
    assert "indep" in order
    assert outcomes[1].ok is False and "dependency" in outcomes[1].error
    assert outcomes[2].ok is True and outcomes[2].digest == "independent"
    # The failed general's patch conflict is surfaced on its own outcome.
    assert outcomes[0].patch_result is not None
    assert outcomes[0].patch_result.action == "conflict"


def test_dependency_cycle_detected(tmp_path):
    parent = _parent(tmp_path / "proj", _cfg())
    specs = [
        subagent.SubagentSpec("explore", "a", child_id="a", depends_on=("b",)),
        subagent.SubagentSpec("explore", "b", child_id="b", depends_on=("a",)),
    ]
    with pytest.raises(ValueError):
        subagent.SubagentScheduler(parent, specs)


def test_unknown_dependency_refused(tmp_path):
    parent = _parent(tmp_path / "proj", _cfg())
    specs = [subagent.SubagentSpec("explore", "a", child_id="a",
                                   depends_on=("nope",))]
    with pytest.raises(ValueError):
        subagent.SubagentScheduler(parent, specs)


# --------------------------------------------------------------------------- #
# 3. hosted concurrent while local batch serializes (survives 429 cooldown)
# --------------------------------------------------------------------------- #

def test_hosted_concurrent_while_local_serializes_survives_429(tmp_path, monkeypatch):
    mgr = leases.ModelLeaseManager()
    _patch_derive(monkeypatch, {
        "qwen9": {"base_url": LOCAL, "model": "Qwen3-9B"},
        "gemini": {"base_url": HOSTED, "model": "gemini", "provider": "gemini"},
    })
    cfg = _cfg(LOCAL, "Qwen3-27B", auto_route_allow_hosted=True)
    parent = _parent(tmp_path / "proj", cfg,
                     client=_client(LOCAL, "Qwen3-27B"),
                     lease=mgr.acquire("parent", LOCAL, "Qwen3-27B", cfg=cfg))
    monkeypatch.setattr(
        diagnostics, "verified_unload_model",
        lambda c, cancel_event=None, verify_eviction=None, reason="model_swap":
        {"ok": True, "model": c.cfg.model, "unloaded": True, "verified": True,
         "skipped": False, "error": ""})

    def client_factory(child_cfg, spec):
        return _client(child_cfg.base_url, child_cfg.model)

    hosted_entered = threading.Event()
    release_hosted = threading.Event()
    local_done = threading.Event()

    def runner(ctx, spec, evidence=None):
        if spec.child_id == "hosted":
            hosted_entered.set()
            # A 429 cooldown parks the hosted worker (on its own thread).
            release_hosted.wait(timeout=15)
            return subagent.SubagentOutcome("verifier", ctx.session_id, True,
                                            "hosted done", [])
        local_done.set()
        return subagent.SubagentOutcome("explore", ctx.session_id, True,
                                        "local done", [])

    specs = [
        subagent.SubagentSpec("verifier", "hosted review", profile="gemini",
                              child_id="hosted"),
        subagent.SubagentSpec("explore", "local", profile="qwen9", child_id="local"),
    ]
    sched = subagent.SubagentScheduler(
        parent, specs, runner=runner, client_factory=client_factory, mgr=mgr)

    t = threading.Thread(target=sched.run)
    t.start()
    # The local worker finished while the hosted worker was still parked in its
    # cooldown (the scheduler never holds the GPU waiting on a hosted 429).
    assert local_done.wait(timeout=10)
    assert hosted_entered.wait(timeout=10)
    assert not release_hosted.is_set()      # still cooling down
    release_hosted.set()
    t.join(timeout=15)

    result = sched.run_result
    assert result is not None
    assert result.outcomes[0].ok and result.outcomes[0].digest == "hosted done"
    assert result.outcomes[1].ok and result.outcomes[1].digest == "local done"
    parent.model_lease.release()
    assert mgr.snapshot()["handoffs"] == []


# --------------------------------------------------------------------------- #
# 4. W083 cancel-child / W084 stale-attempt / durable resume
# --------------------------------------------------------------------------- #

class _FakeBudget:
    def __init__(self):
        self.reserve_log: list[str] = []
        self.settle_log: list[tuple] = []

    def reserve(self, spec, target):
        self.reserve_log.append(spec.child_id)
        return f"tok-{spec.child_id}"

    def settle(self, reservation, actual_usd):
        self.settle_log.append((reservation, actual_usd))


def test_cancel_child_preserves_sibling_and_accounts_usage(tmp_path):
    parent = _parent(tmp_path / "proj", _cfg())
    budget = _FakeBudget()
    started = threading.Event()
    release = threading.Event()

    def runner(ctx, spec, evidence=None):
        if spec.child_id == "1":
            started.set()
            release.wait(timeout=15)
            return subagent.SubagentOutcome("explore", ctx.session_id, True,
                                            "late", [])
        return subagent.SubagentOutcome("explore", ctx.session_id, True,
                                        "sibling", [])

    specs = [subagent.SubagentSpec("explore", "slow", ("a/**",), child_id="1"),
             subagent.SubagentSpec("explore", "fast", ("b/**",), child_id="2")]
    sched = subagent.SubagentScheduler(parent, specs, runner=runner,
                                       budget_guard=budget)
    t = threading.Thread(target=sched.run)
    t.start()
    assert started.wait(timeout=10)
    sched.cancel_child("1")
    release.set()
    t.join(timeout=15)

    result = sched.run_result
    # Sibling result retained.
    assert result.outcomes[1].ok and result.outcomes[1].digest == "sibling"
    # Cancelled child accounted and reported cancelled.
    assert result.outcomes[0].status == "cancelled"
    assert "1" in result.cancelled_children
    assert "1" in budget.reserve_log
    assert any(r == "tok-1" for r, _ in budget.settle_log)


def test_stale_attempt_rejected_after_reassignment(tmp_path):
    parent = _parent(tmp_path / "proj", _cfg())
    sched = subagent.SubagentScheduler(
        parent, [subagent.SubagentSpec("explore", "x", child_id="w1")],
        runner=lambda ctx, spec, evidence=None:
        subagent.SubagentOutcome("explore", ctx.session_id, True, "ok", []))

    # Reassignment bumps the attempt id; a late earlier attempt is stale.
    assert sched.retry_child("w1") == 2
    stale = subagent.SubagentOutcome("explore", "ses", True, "stale", [],
                                     child_id="w1", attempt_id=1)
    sched._record("w1", stale)
    assert sched._outcomes.get("w1") is None      # stale never satisfies a gate

    fresh = subagent.SubagentOutcome("explore", "ses", True, "fresh", [],
                                     child_id="w1", attempt_id=2)
    sched._record("w1", fresh)
    assert sched._outcomes["w1"].digest == "fresh"


def test_durable_resume_skips_completed_runs_remaining(tmp_path):
    root = _init_git(tmp_path / "proj")
    parent = _parent(root, _cfg())
    ckpt = tmp_path / "ckpt"
    subagent.write_subagent_checkpoint(ckpt / "run1.json", {
        "run_id": "run1",
        "attempts": {"w1": 1, "w2": 1},
        "completed": {"w1": {"role": "explore", "session_id": "ses1", "ok": True,
                             "digest": "done", "attempt_id": 1}},
        "in_flight": [],
    })
    order: list[str] = []

    def runner(ctx, spec, evidence=None):
        order.append(spec.child_id)
        return subagent.SubagentOutcome("explore", ctx.session_id, True, "ran", [])

    specs = [subagent.SubagentSpec("explore", "a", ("a/**",), child_id="w1"),
             subagent.SubagentSpec("explore", "b", ("b/**",), child_id="w2")]
    sched = subagent.SubagentScheduler(parent, specs, runner=runner,
                                       run_id="run1", checkpoint_dir=ckpt)
    result = sched.run()
    assert result.paused is False
    assert result.resumed_children == ("w1",)
    assert order == ["w2"]                        # w1 resumed, never re-ran
    assert result.outcomes[0].ok and result.outcomes[0].digest == "done"


def test_durable_resume_pauses_on_ambiguous_in_flight(tmp_path):
    root = _init_git(tmp_path / "proj")
    parent = _parent(root, _cfg())
    ckpt = tmp_path / "ckpt"
    subagent.write_subagent_checkpoint(ckpt / "run2.json", {
        "run_id": "run2",
        "attempts": {"w1": 1, "w2": 1},
        "completed": {"w1": {"role": "explore", "session_id": "ses1", "ok": True,
                             "digest": "done", "attempt_id": 1}},
        "in_flight": ["w2"],
    })
    order: list[str] = []

    def runner(ctx, spec, evidence=None):
        order.append(spec.child_id)
        return subagent.SubagentOutcome("explore", ctx.session_id, True, "ran", [])

    specs = [subagent.SubagentSpec("explore", "a", ("a/**",), child_id="w1"),
             subagent.SubagentSpec("explore", "b", ("b/**",), child_id="w2")]
    sched = subagent.SubagentScheduler(parent, specs, runner=runner,
                                       run_id="run2", checkpoint_dir=ckpt)
    result = sched.run()
    assert result.paused is True
    assert "w2" in result.pause_reason
    assert result.resumed_children == ("w1",)
    assert order == []                            # nothing ran (ambiguous pause)
    assert result.outcomes[0].ok and result.outcomes[0].digest == "done"
    assert result.outcomes[1].ok is False


# --------------------------------------------------------------------------- #
# 5. general carry_over patch-back + W081 conflict + finally cleanup + refusal
# --------------------------------------------------------------------------- #

def test_general_carry_over_patchback_applies_in_scope(tmp_path):
    root = _init_git(tmp_path / "proj")
    (root / "keep.txt").write_text("user edit\n", encoding="utf-8")  # untracked
    cfg = _local_cfg()
    cfg.model = ""
    cfg.base_url = ""
    parent = _parent(root, cfg)

    def runner(ctx, spec, evidence=None):
        assert ctx.root != parent.root            # isolated worktree
        (ctx.root / "src" / "a.py").write_text("PAT = 42\n", encoding="utf-8")
        return subagent.SubagentOutcome("general", ctx.session_id, True,
                                        "edited", [])

    outcomes = subagent.run_parallel_subagents(
        parent, [subagent.SubagentSpec("general", "edit", ("src/a.py",))],
        runner=runner)
    out = outcomes[0]
    assert out.ok
    assert out.patch_result is not None and out.patch_result.action == "applied"
    assert out.files_touched == ("src/a.py",)
    # In-scope edit applied to the parent; carried-over dirty file preserved.
    assert (root / "src" / "a.py").read_text(encoding="utf-8") == "PAT = 42\n"
    assert (root / "keep.txt").read_text(encoding="utf-8") == "user edit\n"
    # Ephemeral worktree cleaned up in finally:.
    listed = {Path(p).resolve() for p in dict(worktree.list_paths(root))}
    assert all("sub-1" not in str(p) for p in listed)


def test_general_out_of_scope_conflict_surfaces_and_retains_proposal(tmp_path):
    root = _init_git(tmp_path / "proj")
    cfg = _local_cfg()
    cfg.model = ""
    cfg.base_url = ""
    parent = _parent(root, cfg)
    events: list[tuple] = []
    parent.event_bus = SimpleNamespace(
        emit=lambda kind, **fields: events.append((kind, fields)))

    def runner(ctx, spec, evidence=None):
        (ctx.root / "out.txt").write_text("out of scope\n", encoding="utf-8")
        return subagent.SubagentOutcome("general", ctx.session_id, True,
                                        "edit", [])

    outcomes = subagent.run_parallel_subagents(
        parent, [subagent.SubagentSpec("general", "edit", ("src/a.py",),
                                       child_id="w1")],
        runner=runner)
    out = outcomes[0]
    # Conflict surfaced; nothing out of scope was written to the parent.
    assert out.patch_result is not None
    assert out.patch_result.action == "conflict"
    assert not (root / "out.txt").exists()
    assert (root / "src" / "a.py").read_text(encoding="utf-8") == "base\n"
    # W081: recoverable .diff proposal retained and a conflict event emitted.
    assert (root / ".pedacito" / "recovery" / "w1.diff").exists()
    assert any(kind == "subagent_conflict" for kind, _ in events)


def test_hosted_refused_when_auto_route_allow_hosted_false(tmp_path, monkeypatch):
    _patch_derive(monkeypatch, {
        "gemini": {"base_url": HOSTED, "model": "gemini", "provider": "gemini"},
    })
    cfg = _cfg(LOCAL, "Qwen3-27B", auto_route_allow_hosted=False)
    parent = _parent(tmp_path / "proj", cfg)
    called = []

    def runner(ctx, spec, evidence=None):
        called.append(spec.child_id)
        return subagent.SubagentOutcome("verifier", ctx.session_id, True, "x", [])

    outcomes = subagent.run_parallel_subagents(
        parent, [subagent.SubagentSpec("verifier", "review", profile="gemini")],
        runner=runner)
    assert called == []                          # zero external traffic
    assert outcomes[0].ok is False
    assert "hosted" in outcomes[0].error


def test_visible_failure_on_missing_client(tmp_path):
    parent = _parent(tmp_path / "proj", _cfg())
    # No runner, no client -> _default_runner must fail visibly (never ok=True).
    outcomes = subagent.run_parallel_subagents(
        parent, [subagent.SubagentSpec("explore", "q")])
    assert outcomes[0].ok is False
    assert "client" in outcomes[0].error.lower()


def test_child_load_failure_reloads_parent_and_preserves_clean_state(tmp_path, monkeypatch):
    mgr = leases.ModelLeaseManager()
    _patch_derive(monkeypatch, {"qwen9": {"base_url": LOCAL, "model": "Qwen3-9B"}})
    cfg = _cfg(LOCAL, "Qwen3-27B")
    parent = _parent(tmp_path / "proj", cfg,
                     client=_client(LOCAL, "Qwen3-27B"),
                     lease=mgr.acquire("parent", LOCAL, "Qwen3-27B", cfg=cfg))
    monkeypatch.setattr(
        diagnostics, "verified_unload_model",
        lambda c, cancel_event=None, verify_eviction=None, reason="model_swap":
        {"ok": True, "model": c.cfg.model, "unloaded": True, "verified": True,
         "skipped": False, "error": ""})

    def client_factory(child_cfg, spec):
        raise RuntimeError("OOM loading child model")

    def runner(ctx, spec, evidence=None):
        return subagent.SubagentOutcome("explore", ctx.session_id, True, "ran", [])

    specs = [subagent.SubagentSpec("explore", "q", ("a/**",), profile="qwen9")]
    sched = subagent.SubagentScheduler(parent, specs, runner=runner,
                                       client_factory=client_factory, mgr=mgr)
    result = sched.run()
    # Child load failure -> recoverable failure, parent reloaded cleanly.
    assert result.outcomes[0].ok is False
    assert "load failed" in result.outcomes[0].error
    assert parent.client.warmups == ["Qwen3-27B"]
    parent.model_lease.release()
    assert mgr.snapshot()["handoffs"] == []


# --------------------------------------------------------------------------- #
# 6. Gate G 9G regression: strict budget, non-git staging, conflict ok=False,
#    KV slot hooks, and the live active-scheduler registry
# --------------------------------------------------------------------------- #

def test_unpriced_hosted_worker_fails_closed_under_strict_budget(tmp_path, monkeypatch):
    from pedacito import delegation_plan
    _patch_derive(monkeypatch, {
        "gemini_h": {"base_url": HOSTED, "model": "gemini", "provider": "gemini"},
    })
    # A profile table WITHOUT price fields -> hosted + unknown pricing (A1).
    cfg = _cfg(LOCAL, "Qwen3-27B", auto_route_allow_hosted=True,
               profiles={"gemini_h": {"base_url": HOSTED, "model": "gemini",
                                      "provider": "gemini"}})
    budget = session_ctx.RunBudget(max_cost_usd=0.001)
    parent = _parent(tmp_path / "proj", cfg)
    ran: list[str] = []

    def runner(ctx, spec, evidence=None):
        ran.append(spec.child_id)
        return subagent.SubagentOutcome("verifier", ctx.session_id, True, "x", [])

    guard = delegation_plan.DelegationBudgetGuard(budget)
    sched = subagent.SubagentScheduler(
        parent, [subagent.SubagentSpec("verifier", "review", profile="gemini_h",
                                        child_id="u1")],
        runner=runner, budget_guard=guard)
    result = sched.run()
    # The unpriced hosted worker never ran, and its outcome is a clean failure.
    assert ran == []
    out = result.outcomes[0]
    assert out.ok is False
    assert "budget" in out.error.lower()


def test_exhausted_budget_refuses_over_cap_worker(tmp_path, monkeypatch):
    from pedacito import delegation_plan
    _patch_derive(monkeypatch, {
        "qwen9": {"base_url": LOCAL, "model": "Qwen3-9B"},
    })
    cfg = _cfg(LOCAL, "Qwen3-27B")
    parent = _parent(tmp_path / "proj", cfg)
    budget = session_ctx.RunBudget(max_cost_usd=0.001)
    budget.spent_usd = 0.002                    # already over the cap
    ran: list[str] = []

    def runner(ctx, spec, evidence=None):
        ran.append(spec.child_id)
        return subagent.SubagentOutcome("explore", ctx.session_id, True, "x", [])

    guard = delegation_plan.DelegationBudgetGuard(budget)
    sched = subagent.SubagentScheduler(
        parent, [subagent.SubagentSpec("explore", "q", ("a/**",), profile="qwen9",
                                        child_id="u2")],
        runner=runner, budget_guard=guard)
    result = sched.run()
    assert ran == []
    assert result.outcomes[0].ok is False
    assert "budget" in result.outcomes[0].error.lower()


def test_non_git_general_worker_uses_isolated_staging(tmp_path):
    root = tmp_path / "proj"                   # NOT a git repo
    root.mkdir()
    (root / "a.txt").write_text("base\n", encoding="utf-8")
    cfg = _local_cfg()
    cfg.model = ""
    cfg.base_url = ""
    parent = _parent(root, cfg)

    def runner(ctx, spec, evidence=None):
        assert ctx.root != parent.root        # isolated staging copy, never parent
        (ctx.root / "a.txt").write_text("child edit\n", encoding="utf-8")
        return subagent.SubagentOutcome("general", ctx.session_id, True,
                                        "edited", [])

    outcomes = subagent.run_parallel_subagents(
        parent, [subagent.SubagentSpec("general", "edit", ("a.txt",))],
        runner=runner)
    out = outcomes[0]
    # Full isolated patch-back pipeline applied the in-scope edit to the parent.
    assert out.ok
    assert out.patch_result is not None and out.patch_result.action == "applied"
    assert out.files_touched == ("a.txt",)
    assert (root / "a.txt").read_text(encoding="utf-8") == "child edit\n"


def test_patch_back_conflict_sets_outcome_not_ok(tmp_path):
    root = _init_git(tmp_path / "proj")
    cfg = _local_cfg()
    cfg.model = ""
    cfg.base_url = ""
    parent = _parent(root, cfg)

    def runner(ctx, spec, evidence=None):
        (ctx.root / "out.txt").write_text("out of scope\n", encoding="utf-8")
        return subagent.SubagentOutcome("general", ctx.session_id, True, "edit", [])

    outcomes = subagent.run_parallel_subagents(
        parent, [subagent.SubagentSpec("general", "edit", ("src/a.py",),
                                        child_id="w1")],
        runner=runner)
    out = outcomes[0]
    assert out.patch_result is not None
    assert out.patch_result.action == "conflict"
    # A conflict must never leave outcome.ok == True.
    assert out.ok is False
    assert out.status == "failed"
    assert out.error
    assert not (root / "out.txt").exists()


def test_kv_save_restore_use_real_slot_cache_hooks(tmp_path):
    cfg = _cfg()
    cfg.kv_cache_persist = True
    parent = _parent(tmp_path / "proj", cfg)
    parent.cfg._agent = SimpleNamespace(
        _messages=[{"role": "system", "content": "s"}])

    sched = subagent.SubagentScheduler(parent, [])

    class RealClient:
        def __init__(self):
            self.saved: list = []
            self.restored: list = []

        def _slot_cache_save(self, messages):
            self.saved.append(messages)
            return True

        def _slot_cache_restore(self, messages):
            self.restored.append(messages)
            return True

    client = RealClient()
    msgs = [[{"role": "system", "content": "s"}]]
    assert sched._kv_save(client) is True
    assert client.saved == msgs
    assert sched._kv_saved is True
    assert sched._kv_restore(client) is True
    assert client.restored == msgs
    assert sched._kv_restored is True


def test_kv_save_restore_fallback_to_test_double_hooks(tmp_path):
    cfg = _cfg()
    cfg.kv_cache_persist = True
    parent = _parent(tmp_path / "proj", cfg)
    sched = subagent.SubagentScheduler(parent, [])

    class TestDoubleClient:
        def __init__(self):
            self.saved = 0
            self.restored = 0

        def save_slot_cache(self):
            self.saved += 1
            return True

        def restore_slot_cache(self):
            self.restored += 1
            return True

    client = TestDoubleClient()
    assert sched._kv_save(client) is True
    assert client.saved == 1
    assert sched._kv_restore(client) is True
    assert client.restored == 1


def test_active_scheduler_registry_cancel_active_child(tmp_path):
    parent = _parent(tmp_path / "proj", _cfg())
    sched = subagent.SubagentScheduler(
        parent, [subagent.SubagentSpec("explore", "q", ("a/**",), child_id="w1")])
    subagent.register_active_scheduler(sched)
    try:
        assert subagent.cancel_active_child("w1") is True
        assert "w1" in sched._cancelled_children
        assert sched._cancel_events["w1"].is_set()
        assert subagent.cancel_active_child("nope") is False
    finally:
        subagent.unregister_active_scheduler(sched)


def test_active_scheduler_registry_cancel_all_children(tmp_path):
    parent = _parent(tmp_path / "proj", _cfg())
    sched = subagent.SubagentScheduler(
        parent, [subagent.SubagentSpec("explore", "q", ("a/**",), child_id="w1"),
                 subagent.SubagentSpec("explore", "r", ("b/**",), child_id="w2")])
    subagent.register_active_scheduler(sched)
    try:
        assert subagent.cancel_all_active_children() == 1
        assert sched._cancel_events["w1"].is_set()
        assert sched._cancel_events["w2"].is_set()
        # A non-matching root scope cancels nothing.
        assert subagent.cancel_all_active_children(root=tmp_path / "other") == 0
    finally:
        subagent.unregister_active_scheduler(sched)


def test_active_scheduler_auto_registered_during_run(tmp_path):
    parent = _parent(tmp_path / "proj", _cfg())
    specs = [subagent.SubagentSpec("explore", "q", ("a/**",), child_id="w1")]
    seen: list[set] = []

    def runner(ctx, spec, evidence=None):
        # While the scheduler runs, it must be discoverable in the registry.
        with subagent._active_schedulers_lock:
            seen.append(set(subagent._active_schedulers))
        return subagent.SubagentOutcome("explore", ctx.session_id, True, "x", [])

    sched = subagent.SubagentScheduler(parent, specs, runner=runner)
    result = sched.run()
    assert result.outcomes[0].ok and result.outcomes[0].digest == "x"
    assert seen and id(sched) in seen[0]
    # After the run it is unregistered (nothing left to cancel).
    assert id(sched) not in subagent._active_schedulers
    assert subagent.cancel_active_child("w1") is False
