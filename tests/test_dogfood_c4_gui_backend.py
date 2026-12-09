"""Deterministic regression tests for R-403 GUI backend repairs.

Covers the four defects fixed in Repair Work Package R-403:

* C2 (Critical): ``POST /api/gui/sessions/new`` activates the new tab and
  returns ``active_session_id`` + ``profile`` (with ``activate`` default true).
* H1 (High): pausing/stopping a campaign releases the job slot so a resume no
  longer returns a permanent 409.
* H3 (High): an explicit thinking-level selection is never overridden by the
  routine-task auto-recommender; ``/api/trace/runs`` lists every GUI session;
  each turn gets its own trace-run key.
* H4 (High): a completed job's usage/cache telemetry merges back into the
  session's shared client so ``/api/state`` reflects real spend immediately.

Every test is offline and deterministic (no model server, no network).
"""
from __future__ import annotations

import json
import sys
import threading
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import events, session_ctx  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.gui import core, jobs, server  # noqa: E402
from pedacito.gui.routes import campaign as campaign_routes  # noqa: E402
from test_gui import gui as _shared_gui  # noqa: F401,E402


@pytest.fixture
def gui(_shared_gui):  # noqa: F811
    yield _shared_gui
    for sid in core.REGISTRY.list_ids():
        if sid != core.REGISTRY.default_id:
            core.REGISTRY.remove(sid)


def _write_events(root: Path, records: list[dict],
                  name: str = "20260101-000000-1.jsonl") -> Path:
    d = root / ".pedacito" / events.EVENT_DIR
    d.mkdir(parents=True, exist_ok=True)
    path = d / name
    path.write_text("".join(json.dumps(r) + "\n" for r in records),
                    encoding="utf-8")
    return path


def _ev(kind: str, seq: int, session_id: str, t: float | None = None,
        **fields) -> dict:
    return {"t": float(t if t is not None else seq), "kind": kind,
            "session_id": session_id, "seq": seq, **fields}


# ============================================================================ #
# C2: /api/gui/sessions/new activation
# ============================================================================ #

def test_new_session_activates_and_reports_profile(gui):
    status, body = gui.post("/api/gui/sessions/new", {"title": "Tab Two"})
    assert status == 200 and body["ok"] is True
    sid = body["session_id"]
    assert body["active_session_id"] == sid
    assert "profile" in body
    assert core.REGISTRY.active_id() == sid


def test_new_session_activate_false_keeps_the_current_tab(gui):
    status, first = gui.post("/api/gui/sessions/new", {"title": "A"})
    assert status == 200 and first["ok"] is True
    status, second = gui.post("/api/gui/sessions/new",
                              {"title": "B", "activate": False})
    assert status == 200 and second["ok"] is True
    # The second tab is created but does not steal the active pointer.
    assert second["active_session_id"] == first["session_id"]
    assert core.REGISTRY.active_id() == first["session_id"]
    assert second["session_id"] != first["session_id"]


def test_registry_active_tracks_activate_and_remove():
    st = core.REGISTRY.create_session(title="X")
    try:
        assert core.REGISTRY.active_id() == st.session_id
        core.REGISTRY.activate(core.REGISTRY.default_id)
        assert core.REGISTRY.active_id() == core.REGISTRY.default_id
    finally:
        core.REGISTRY.remove(st.session_id)
    # Removing the active tab resets the pointer to the default.
    assert core.REGISTRY.active_id() == core.REGISTRY.default_id


# ============================================================================ #
# H1: campaign pause/stop releases the job slot
# ============================================================================ #

def test_release_stale_campaign_job_clears_a_cancelled_slot():
    st = core.STATE._resolve()
    job = core.Job(93, "campaign", "campaign y")
    job.active = True
    job.cancelled = True
    job.thread = None
    with st.lock:
        st.job = job
    try:
        campaign_routes._release_stale_campaign_job()
        assert job.active is False
    finally:
        with st.lock:
            st.job = None


def test_release_stale_campaign_job_clears_a_stuck_cancelled_worker():
    # A cancelled campaign whose worker never settles must still be released
    # (the exact "stays occupied until restart" H1 symptom).
    st = core.STATE._resolve()
    job = core.Job(95, "campaign", "campaign stuck")
    job.active = True
    job.cancelled = True
    job.thread = None
    with st.lock:
        st.job = job
    try:
        campaign_routes._release_stale_campaign_job(timeout=0.0)
        assert job.active is False
    finally:
        with st.lock:
            st.job = None


def test_release_stale_campaign_job_keeps_a_live_campaign():
    st = core.STATE._resolve()
    job = core.Job(94, "campaign", "campaign z")
    job.active = True
    job.cancelled = False  # still genuinely running
    with st.lock:
        st.job = job
    try:
        campaign_routes._release_stale_campaign_job()
        assert job.active is True
    finally:
        with st.lock:
            st.job = None


def test_release_stale_campaign_job_ignores_a_task_job():
    st = core.STATE._resolve()
    job = core.Job(96, "task", "a task")
    job.active = True
    job.cancelled = True
    with st.lock:
        st.job = job
    try:
        campaign_routes._release_stale_campaign_job()
        assert job.active is True  # never releases a non-campaign job
    finally:
        with st.lock:
            st.job = None


# ============================================================================ #
# H3: explicit thinking override + per-run trace keying
# ============================================================================ #

def test_explicit_thinking_override_disables_the_orchestrator():
    cfg = Config(model="gemini-2.5-pro", provider="gemini",
                 base_url="https://generativelanguage.googleapis.com/v1beta")
    core.apply_thinking_override(cfg, "high")
    assert cfg.thinking_level == "high"
    assert cfg.allow_orchestrator_thinking_override is False

    # "default" re-enables the orchestrator's own policy.
    core.apply_thinking_override(cfg, "default")
    assert cfg.allow_orchestrator_thinking_override is True


def test_trace_runs_lists_every_session(tmp_path, monkeypatch):
    _write_events(tmp_path, [
        _ev("step", 1, "gui-default", action="read", file="a.py"),
        _ev("exit", 2, "gui-default", code=0),
        _ev("step", 3, "gui-abc123", action="read", file="b.py"),
        _ev("exit", 4, "gui-abc123", code=0),
    ])
    state = types.SimpleNamespace(root=tmp_path, session_id="gui-default",
                                  lock=threading.RLock())
    monkeypatch.setattr(server, "STATE", state)
    status, payload = server._trace_runs({})
    assert status == 200 and payload["ok"] is True
    ids = {row["run_id"] for row in payload["runs"]}
    assert {"gui-default", "gui-abc123"} <= ids


def test_run_started_at_reads_the_per_run_marker(tmp_path, monkeypatch):
    _write_events(tmp_path, [
        _ev("run_start", 1, "gui-default-run1", started_at=1234.5,
            model="m"),
        _ev("step", 2, "gui-default-run1", action="read", file="a.py"),
        _ev("exit", 3, "gui-default-run1", code=0),
    ])
    state = types.SimpleNamespace(root=tmp_path, session_id="gui-default",
                                  lock=threading.RLock())
    monkeypatch.setattr(server, "STATE", state)
    from pedacito.gui.routes import settings as settings_routes
    assert settings_routes._run_started_at(tmp_path, "gui-default-run1") \
        == pytest.approx(1234.5)
    assert settings_routes._run_started_at(tmp_path, "nope") == 0.0


def test_spawn_assigns_a_fresh_trace_run_key(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    st = core.REGISTRY.default()
    with st.lock:
        st.root = root
        st.cfg = Config(model="m", provider="p", base_url="http://127.0.0.1/v1")
    job = jobs.spawn("ask", "q", lambda _job: None, _target_state=st)
    try:
        assert job is not None
        assert job.run_id and job.run_id.startswith(st.session_id + "-")
        assert job.run_id != st.session_id
        # The per-run marker is written under the run key (not the tab id).
        d = root / ".pedacito" / events.EVENT_DIR
        records = []
        for p in d.glob("*.jsonl"):
            records.extend(json.loads(line) for line in
                           p.read_text(encoding="utf-8").splitlines()
                           if line.strip())
        starts = [r for r in records if r.get("kind") == "run_start"]
        assert any(r.get("session_id") == job.run_id for r in starts)
    finally:
        if job is not None and job.thread is not None:
            job.thread.join(timeout=5)
        with st.lock:
            st.root = None
            st.cfg = None


def test_run_events_are_tagged_with_the_run_key_not_the_tab_id(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    st = core.REGISTRY.default()
    with st.lock:
        st.root = root
        st.cfg = Config(model="m", provider="p", base_url="http://127.0.0.1/v1")

    def body(job):
        # The loop emits through events.get(root, cfg) under the run's context.
        events.get(root, session_ctx.current_session().cfg).emit(
            "step", action="read", file="a.py")

    job = jobs.spawn("task", "t", body, _target_state=st)
    try:
        assert job is not None
        job.thread.join(timeout=5)
        d = root / ".pedacito" / events.EVENT_DIR
        records = []
        for p in d.glob("*.jsonl"):
            records.extend(json.loads(line) for line in
                           p.read_text(encoding="utf-8").splitlines()
                           if line.strip())
        steps = [r for r in records if r.get("kind") == "step"]
        assert steps
        assert all(r.get("session_id") == job.run_id for r in steps)
        assert all(r.get("session_id") != st.session_id for r in steps)
    finally:
        with st.lock:
            st.root = None
            st.cfg = None


# ============================================================================ #
# H4: completed-run usage merges back into the shared client
# ============================================================================ #

class _FakeClient:
    def __init__(self):
        self.stats = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0,
                      "total_tokens": 0, "reasoning_tokens": 0,
                      "cached_tokens": 0, "cache_write_tokens": 0,
                      "seconds": 0.0, "cost": 0.0, "by_site": {}}
        self._stats_lock = threading.RLock()
        self.last_cache_hit_at = 0.0
        self.last_prompt_tokens = 0
        self.last_completion_tokens = 0


def test_merge_client_usage_folds_stats_and_cache_hit_back():
    shared = _FakeClient()
    isolated = _FakeClient()
    isolated.stats.update(calls=3, prompt_tokens=1200, completion_tokens=340,
                          total_tokens=1540, cached_tokens=400,
                          cache_write_tokens=50, seconds=2.5, cost=0.0012)
    isolated.stats["by_site"]["gather"] = {
        "calls": 2, "prompt_tokens": 1000, "completion_tokens": 200,
        "cached_tokens": 300, "cache_write_tokens": 40, "cost": 0.001}
    isolated.last_cache_hit_at = 5000.0
    isolated.last_prompt_tokens = 1200

    jobs._merge_client_usage(shared, isolated)

    assert shared.stats["calls"] == 3
    assert shared.stats["prompt_tokens"] == 1200
    assert shared.stats["completion_tokens"] == 340
    assert shared.stats["cached_tokens"] == 400
    assert shared.stats["cost"] == pytest.approx(0.0012)
    assert shared.stats["by_site"]["gather"]["calls"] == 2
    assert shared.stats["by_site"]["gather"]["cost"] == pytest.approx(0.001)
    assert shared.last_cache_hit_at == 5000.0
    assert shared.last_prompt_tokens == 1200


def test_merge_client_usage_accumulates_and_keeps_newer_cache_hit():
    shared = _FakeClient()
    shared.stats.update(calls=1, prompt_tokens=100, completion_tokens=10,
                        cost=0.0001)
    shared.last_cache_hit_at = 9000.0
    isolated = _FakeClient()
    isolated.stats.update(calls=2, prompt_tokens=200, completion_tokens=20,
                          cost=0.0002)
    isolated.last_cache_hit_at = 1000.0  # older than the shared one

    jobs._merge_client_usage(shared, isolated)

    assert shared.stats["calls"] == 3
    assert shared.stats["prompt_tokens"] == 300
    assert shared.stats["cost"] == pytest.approx(0.0003)
    assert shared.last_cache_hit_at == 9000.0  # kept the newer hit


def test_merge_client_usage_is_a_noop_for_same_or_none():
    client = _FakeClient()
    client.stats["calls"] = 1
    jobs._merge_client_usage(client, client)  # same object: no-op
    jobs._merge_client_usage(None, client)    # no shared: no-op
    jobs._merge_client_usage(client, None)    # no isolated: no-op
    assert client.stats["calls"] == 1
