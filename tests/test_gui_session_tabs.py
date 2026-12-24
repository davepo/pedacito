"""WP-5402: GUI session tabs (registry helpers, tab routes, session routing)."""
from __future__ import annotations

import http.client
import json
import socket
import threading
import time

import pytest

from pedacito.gui import core
from test_gui import gui  # noqa: F401  (the shared server fixture)


@pytest.fixture
def tabs(gui):  # noqa: F811
    yield gui
    for sid in core.REGISTRY.list_ids():
        if sid != core.REGISTRY.default_id:
            core.REGISTRY.remove(sid)


def _new_tab(gui, title=""):  # noqa: F811
    status, body = gui.post("/api/gui/sessions/new", {"title": title})
    assert status == 200 and body["ok"], body
    return body["session_id"]


def test_create_session_copies_project_from_default(tabs, tmp_path):
    project = tmp_path / "proj"
    project.mkdir()
    core.STATE.root = project
    st = core.REGISTRY.create_session(title="Scratch")
    try:
        assert st.session_id != core.REGISTRY.default_id
        assert st.session_id.startswith("gui-")
        assert core.REGISTRY.get(st.session_id, create=False) is st
        assert st.root == project
        assert st.title == "Scratch"
        assert st.thread_id and st.thread_id in st.threads
    finally:
        core.REGISTRY.remove(st.session_id)
        core.STATE.root = None


def test_create_session_honours_an_explicit_root_and_rejects_duplicates(tabs, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    st = core.REGISTRY.create_session(session_id="tab-explicit", root=other)
    try:
        assert st.root == other
        assert st.idx is None and st.client is None
        with pytest.raises(ValueError):
            core.REGISTRY.create_session(session_id="tab-explicit")
    finally:
        core.REGISTRY.remove("tab-explicit")


def test_attention_state_follows_the_job_lifecycle(tabs):
    st = core.REGISTRY.create_session(session_id="tab-attention")
    try:
        assert st.attention_state() == "idle"
        job = st.begin_job("ask", "question")
        assert st.attention_state() == "running"
        st.end_job(job)
        assert st.attention_state() == "done"
        job = st.begin_job("ask", "again")
        st.end_job(job, error="boom")
        assert st.attention_state() == "failed"
        job = st.begin_job("ask", "third")
        st.end_job(job)
        st.pending_permission = {"id": 1, "tool": "shell"}
        assert st.attention_state() == "waiting_permission"
        st.pending_permission = None
    finally:
        core.REGISTRY.remove("tab-attention")


def test_list_summaries_is_in_memory_and_carries_every_field(tabs):
    sid = _new_tab(tabs, "Refactor")
    rows = {row["session_id"]: row for row in core.REGISTRY.list_summaries()}
    assert list(rows)[0] == core.REGISTRY.default_id
    row = rows[sid]
    assert row["title"] == "Refactor"
    assert row["attention_state"] == "idle"
    assert row["status"] == "idle"
    assert row["has_pending_permission"] is False
    assert row["queue_len"] == 0
    assert row["lease_wait"] is False
    assert set(row) == {"session_id", "title", "root", "profile", "model",
                        "attention_state", "status", "has_pending_permission",
                        "queue_len", "lease_wait", "updated_at"}


def test_status_exposes_attention_and_the_tab_list(tabs):
    sid = _new_tab(tabs)
    status, body = tabs.get("/api/state?lite=1")
    assert status == 200
    assert body["attention_state"] == "idle"
    assert sid in {row["session_id"] for row in body["gui_sessions"]}


def test_get_gui_sessions_lists_tabs_and_the_default(tabs):
    sid = _new_tab(tabs)
    status, body = tabs.get("/api/gui/sessions")
    assert status == 200 and body["ok"] is True
    assert body["active_session_id"] == core.REGISTRY.default_id
    ids = [row["session_id"] for row in body["sessions"]]
    assert core.REGISTRY.default_id in ids and sid in ids


def test_post_new_tab_returns_the_new_id(tabs):
    status, body = tabs.post("/api/gui/sessions/new", {"title": "  Fresh  "})
    assert status == 200 and body["ok"] is True
    sid = body["session_id"]
    assert core.REGISTRY.get(sid, create=False) is not None
    row = next(r for r in body["sessions"] if r["session_id"] == sid)
    assert row["title"] == "Fresh"


def test_post_close_removes_a_tab_and_refuses_the_default(tabs):
    sid = _new_tab(tabs)
    status, body = tabs.post("/api/gui/sessions/close", {"session_id": sid})
    assert status == 200 and body["ok"] is True
    assert core.REGISTRY.get(sid, create=False) is None
    assert sid not in {r["session_id"] for r in body["sessions"]}

    status, body = tabs.post("/api/gui/sessions/close",
                             {"session_id": core.REGISTRY.default_id})
    assert status == 400 and body["ok"] is False
    assert core.REGISTRY.get(core.REGISTRY.default_id, create=False) is not None

    status, body = tabs.post("/api/gui/sessions/close", {"session_id": "nope"})
    assert status == 404
    status, body = tabs.post("/api/gui/sessions/close", {})
    assert status == 400


def test_header_routes_state_to_the_addressed_tab(tabs):
    sid = _new_tab(tabs)
    core.REGISTRY.get(sid).add_message("user", "only-in-the-new-tab")
    core.STATE.add_message("user", "only-in-the-default-tab")

    status, _h, data = tabs.req("GET", "/api/state",
                                headers={"X-Pedacito-Session": sid})
    assert status == 200
    scoped = json.loads(data)
    texts = json.dumps(scoped["messages"])
    assert "only-in-the-new-tab" in texts
    assert "only-in-the-default-tab" not in texts

    status, body = tabs.get("/api/state")
    assert "only-in-the-default-tab" in json.dumps(body["messages"])
    assert "only-in-the-new-tab" not in json.dumps(body["messages"])


def test_query_param_routes_state_to_the_addressed_tab(tabs):
    sid = _new_tab(tabs)
    core.REGISTRY.get(sid).add_message("user", "query-scoped")
    status, body = tabs.get(f"/api/state?session_id={sid}")
    assert status == 200
    assert "query-scoped" in json.dumps(body["messages"])
    assert body["attention_state"] == "idle"


def test_unknown_session_is_refused_with_404(tabs):
    status, body = tabs.get("/api/state?session_id=ghost")
    assert status == 404 and body["ok"] is False
    status, _h, _d = tabs.req("GET", "/api/state",
                              headers={"X-Pedacito-Session": "ghost"})
    assert status == 404


def test_events_stream_is_scoped_to_the_addressed_tab(tabs):
    sid = _new_tab(tabs)
    conn = http.client.HTTPConnection("127.0.0.1", tabs.port, timeout=10)
    conn.request("GET", f"/events?session_id={sid}&since=0")
    resp = conn.getresponse()
    assert resp.status == 200
    core.REGISTRY.get(sid).add_message("system", "tab-event")
    seen = []
    deadline = time.time() + 5
    while time.time() < deadline and not seen:
        line = resp.fp.readline().decode()
        if line.startswith("data:"):
            seen.append(json.loads(line[5:]))
    conn.close()
    assert seen and "tab-event" in json.dumps(seen[0])


def test_closed_sse_streams_release_handlers_promptly(tabs):
    """Rapid tab switches close the previous EventSource; the server must
    release each accepted SSE socket/thread promptly instead of lingering
    through two 15s keepalive timeouts (~30s)."""
    sids = [core.REGISTRY.default_id]
    for _ in range(5):
        sids.append(_new_tab(tabs))
    baseline = set(threading.enumerate())

    def extra_workers():
        return [t for t in threading.enumerate()
                if t not in baseline and t.is_alive()]

    conns = []
    for sid in sids:
        sock = socket.create_connection(("127.0.0.1", tabs.port), timeout=5)
        sock.sendall(
            f"GET /events?session_id={sid}&since=0 HTTP/1.1\r\n"
            f"Host: 127.0.0.1\r\n\r\n".encode()
        )
        data = b""
        deadline = time.monotonic() + 5
        while b"retry: 1500" not in data and time.monotonic() < deadline:
            chunk = sock.recv(4096)
            if not chunk:
                break
            data += chunk
        assert b"retry: 1500" in data, data
        conns.append(sock)
    assert len(extra_workers()) >= len(sids)
    for sock in conns:
        sock.close()
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and extra_workers():
        time.sleep(0.05)
    assert not extra_workers(), "closed SSE handlers lingered after client close"
