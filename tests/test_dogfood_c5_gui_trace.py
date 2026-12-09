"""Deterministic regression tests for Repair Work Package R-503.

Covers the four defects fixed in R-503:

* H1 (High): a JSON body's ``session_id`` is honoured on ``/api/ask``,
  ``/api/run``, ``/api/chat`` and ``/api/auto`` (the header/query still wins
  when both are present; an unknown body session returns 404 instead of
  silently targeting the default tab).
* H3 (High): ``/api/trace?run=latest`` selects the addressed session's latest
  run (prefix-matching the per-turn ``<tab>-<8hex>`` run keys) over an
  unrelated CLI run, and trace spans preserve ``cost``, ``thinking_level``,
  ``thinking_policy`` and ``routing``.
* H4 (High): campaign pause/takeover marks the running campaign job cancelled
  so an immediate resume can join/release the slot instead of answering 409.
* M5 (Medium): campaign endpoints accept ``?campaign_id=`` as well as ``?id=``.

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

from pedacito import autopsy, events, session_ctx, trace_store  # noqa: E402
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
# H1: JSON body session_id
# ============================================================================ #

def test_resolve_post_session_reads_the_json_body():
    st = core.REGISTRY.create_session(title="H1 body")
    try:
        sid, err = core.resolve_post_session({"session_id": st.session_id})
        assert sid == st.session_id and err is None
    finally:
        core.REGISTRY.remove(st.session_id)


def test_resolve_post_session_header_wins_over_body():
    header_tab = core.REGISTRY.create_session(title="header")
    body_tab = core.REGISTRY.create_session(title="body")
    try:
        ctx = session_ctx.SessionContext(session_id=header_tab.session_id)
        with session_ctx.use_session(ctx):
            sid, err = core.resolve_post_session(
                {"session_id": body_tab.session_id})
        assert sid == header_tab.session_id and err is None
    finally:
        core.REGISTRY.remove(header_tab.session_id)
        core.REGISTRY.remove(body_tab.session_id)


def test_resolve_post_session_unknown_body_session_is_refused():
    sid, err = core.resolve_post_session({"session_id": "ghost-tab"})
    assert sid == ""
    assert err == (404, {"ok": False, "detail": "unknown session 'ghost-tab'"})


def test_run_route_honours_body_session_id(monkeypatch):
    st = core.REGISTRY.create_session(title="Target")
    try:
        seen: dict[str, str] = {}

        def fake_spawn(kind, title, fn, *, echo=None, _target_state=None):
            sess = session_ctx.current_session()
            seen["sid"] = str(getattr(sess, "session_id", "") or "")
            return core.Job(1, kind, title)

        monkeypatch.setattr(jobs, "spawn", fake_spawn)
        status, payload = server._run(
            {}, {"mode": "explain", "text": "hi", "session_id": st.session_id})
        assert status == 202, payload
        assert seen["sid"] == st.session_id
    finally:
        core.REGISTRY.remove(st.session_id)


def test_chat_route_refuses_an_unknown_body_session():
    status, payload = server._chat(
        {}, {"prompt": "hi", "session_id": "ghost-tab"})
    assert status == 404
    assert payload["ok"] is False


def test_ask_body_session_id_targets_the_named_tab(gui, monkeypatch):
    monkeypatch.setattr(jobs, "run_explain", lambda job, opts: None)
    status, body = gui.post("/api/gui/sessions/new", {"title": "Target"})
    assert status == 200 and body["ok"] is True, body
    sid = body["session_id"]
    default = core.REGISTRY.default()
    with default.lock:
        default.job = core.Job(990, "task", "busy")
    try:
        status, resp = gui.post("/api/ask", {"text": "hi", "session_id": sid})
        assert status == 202, resp
        assert resp["ok"] is True
    finally:
        with default.lock:
            default.job = None
        core.REGISTRY.remove(sid)


# ============================================================================ #
# H3: latest-run scoping + span fields
# ============================================================================ #

def test_resolve_latest_run_prefers_the_sessions_run(tmp_path):
    from pedacito.gui.routes import settings as settings_routes
    # The CLI `generate_image` run is newer on disk; the GUI tab's run is keyed
    # `<tab>-<8hex>` and must win for that tab.
    _write_events(tmp_path, [
        _ev("step", 1, "gui-tab-abc12345", action="read", file="a.py"),
        _ev("exit", 2, "gui-tab-abc12345", code=0),
    ], name="20260101-000000-1.jsonl")
    _write_events(tmp_path, [
        _ev("step", 3, "cli-image", action="image", file="x.png"),
        _ev("exit", 4, "cli-image", code=0),
    ], name="20260101-000001-2.jsonl")
    assert settings_routes._resolve_latest_run(
        tmp_path, "gui-tab") == "gui-tab-abc12345"


def test_trace_latest_endpoint_scopes_to_the_session(tmp_path, monkeypatch):
    _write_events(tmp_path, [
        _ev("step", 1, "gui-tab-abc12345", action="read", file="a.py"),
        _ev("exit", 2, "gui-tab-abc12345", code=0),
    ], name="20260101-000000-1.jsonl")
    _write_events(tmp_path, [
        _ev("step", 3, "cli-image", action="image", file="x.png"),
        _ev("exit", 4, "cli-image", code=0),
    ], name="20260101-000001-2.jsonl")
    state = types.SimpleNamespace(root=tmp_path, session_id="gui-tab",
                                  lock=threading.RLock())
    monkeypatch.setattr(server, "STATE", state)
    status, payload = server._trace({"run": ["latest"]})
    assert status == 200 and payload["ok"] is True
    assert payload["run"] == "gui-tab-abc12345"


def test_timeline_events_preserve_cost_and_thinking_level(tmp_path):
    _write_events(tmp_path, [
        _ev("call", 1, "s1", prompt_tokens=10, completion_tokens=2,
            cost=0.125, thinking_level="high", model="m", provider="p",
            seconds=0.5),
        _ev("exit", 2, "s1", code=0),
    ])
    evs, run_key, _started = autopsy.timeline_events(tmp_path, "s1")
    assert run_key == "s1"
    call = next(e for e in evs if e["kind"] == "call")
    assert call["cost"] == 0.125
    assert call["thinking_level"] == "high"


def test_trace_spans_carry_cost_thinking_level_and_thinking_policy(tmp_path):
    _write_events(tmp_path, [
        _ev("call", 1, "s1", prompt_tokens=10, completion_tokens=2,
            cost=0.125, thinking_level="high", model="m", provider="p",
            seconds=0.5),
        _ev("thinking_policy", 2, "s1", requested_level="low",
            effective_level="medium", clamped=True, reason="wp cap"),
        _ev("exit", 3, "s1", code=0),
    ])
    trace = trace_store.build_execution_trace(tmp_path)
    llm = [s for s in trace.spans if s.kind == "llm_call"][0]
    assert llm.payload["cost"] == 0.125
    assert llm.payload["thinking_level"] == "high"

    gate = [s for s in trace.spans
            if s.kind == "gate" and "thinking_policy" in s.name]
    assert gate
    tp = gate[0].payload["thinking_policy"]
    assert tp["effective_level"] == "medium"
    assert tp["clamped"] is True


def test_trace_spans_carry_routing(tmp_path):
    _write_events(tmp_path, [
        _ev("call", 1, "s1", prompt_tokens=5, completion_tokens=1,
            model="m", provider="p", seconds=0.1, router_backend="model2vec",
            router_model="m2v", router_confidence=0.7, router_latency_ms=1.5,
            router_route="task"),
        _ev("exit", 2, "s1", code=0),
    ])
    trace = trace_store.build_execution_trace(tmp_path)
    llm = [s for s in trace.spans if s.kind == "llm_call"][0]
    assert llm.payload["routing"]["backend"] == "model2vec"
    assert llm.payload["routing"]["route"] == "task"


# ============================================================================ #
# H4: campaign pause/takeover cancels the running job
# ============================================================================ #

def test_signal_campaign_job_marks_a_running_campaign_cancelled():
    st = core.STATE._resolve()
    job = core.Job(101, "campaign", "campaign x")
    job.active = True
    job.cancelled = False
    job.thread = None
    with st.lock:
        st.job = job
    try:
        campaign_routes._signal_campaign_job()
        assert job.cancelled is True
        assert job.cancel_event.is_set()
    finally:
        with st.lock:
            st.job = None


def test_signal_campaign_job_ignores_a_non_campaign_job():
    st = core.STATE._resolve()
    job = core.Job(102, "task", "a task")
    job.active = True
    job.cancelled = False
    job.thread = None
    with st.lock:
        st.job = job
    try:
        campaign_routes._signal_campaign_job()
        assert job.cancelled is False
    finally:
        with st.lock:
            st.job = None


def test_signal_campaign_job_is_idempotent():
    st = core.STATE._resolve()
    job = core.Job(103, "campaign", "campaign y")
    job.active = True
    job.cancelled = True  # already cancelled
    job.thread = None
    with st.lock:
        st.job = job
    try:
        campaign_routes._signal_campaign_job()
        assert job.cancelled is True
    finally:
        with st.lock:
            st.job = None


# ============================================================================ #
# M5: campaign id query params
# ============================================================================ #

def test_campaign_id_accepts_campaign_id_query_param():
    assert campaign_routes._campaign_id(
        {"campaign_id": ["abc123"]}, {}) == "abc123"
    assert campaign_routes._campaign_id({"id": ["xyz"]}, {}) == "xyz"
    # The body wins over the query string.
    assert campaign_routes._campaign_id(
        {"campaign_id": ["q"]}, {"id": "body-id"}) == "body-id"
    assert campaign_routes._campaign_id({}, {"campaign_id": "b"}) == "b"
    assert campaign_routes._campaign_id({}, {}) == ""
