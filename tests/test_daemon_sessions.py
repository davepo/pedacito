"""Daemon session registry, bearer auth, SSE replay and ACP/RPC scoping."""
from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import acp, cli, daemon, rpc  # noqa: E402
from pedacito import review as review_mod  # noqa: E402
from pedacito.config import Config  # noqa: E402


def _request(info, method, path, body=None, *, token=None, timeout=4.0):
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if token is not None:
        headers["X-Pedacito-Token"] = token
    req = urllib.request.Request(
        str(info["url"]).rstrip("/") + path, data=data, headers=headers,
        method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as response:
            raw = response.read()
            status = int(getattr(response, "status", 200) or 200)
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        status = int(exc.code)
    payload = json.loads(raw.decode("utf-8")) if raw else {}
    return status, payload


@pytest.fixture
def server(tmp_path):
    state = tmp_path / "state"
    srv = daemon.DaemonServer(state_dir=state)
    info = srv.start()
    yield srv, info, state
    srv.stop()


def test_rejects_non_loopback_hosts():
    for host in ("0.0.0.0", "192.168.1.5", "example.com"):
        with pytest.raises(ValueError):
            daemon.DaemonServer(host=host)


def test_requires_the_per_run_bearer_token(server):
    srv, info, _state = server
    status, payload = _request(info, "GET", "/v1/health")
    assert status == 401 and payload["error"] == "unauthorized"
    status, payload = _request(info, "GET", "/v1/health", token="wrong")
    assert status == 401
    status, payload = _request(info, "GET", "/v1/health",
                               token=info["token"])
    assert status == 200
    assert payload["protocol_version"] == "0.5.2"
    assert payload["ok"] is True


def test_non_ascii_token_header_returns_401_not_500(server):
    srv, info, _state = server
    # A non-ASCII header value must compare cleanly (401), not crash the
    # handler into a 500 TypeError from hmac.compare_digest.
    status, payload = _request(info, "GET", "/v1/health",
                               token="caf\u00e9-token")
    assert status == 401
    assert payload["error"] == "unauthorized"


def test_discovery_file_is_created_and_removed(tmp_path):
    state = tmp_path / "state"
    srv = daemon.DaemonServer(state_dir=state)
    assert daemon.read_daemon_info(state) is None
    info = srv.start()
    path = state / "daemon.json"
    assert path.is_file()
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert stored["protocol_version"] == "0.5.2"
    assert stored["pid"] == info["pid"]
    assert stored["token"] == info["token"]
    assert daemon.read_daemon_info(state)["url"] == info["url"]
    srv.stop()
    assert not path.exists()
    assert daemon.read_daemon_info(state) is None


def _git_repo(root: Path) -> bool:
    if not shutil.which("git"):
        return False
    env = {**os.environ,
           "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
    commands = [
        ["git", "init"],
        ["git", "config", "user.email", "t@example.com"],
        ["git", "config", "user.name", "t"],
        ["git", "add", "."],
        ["git", "commit", "-m", "init"],
    ]
    for i, cmd in enumerate(commands):
        if i == 3:
            (root / "README.md").write_text("init\n", encoding="utf-8")
        result = subprocess.run(cmd, cwd=str(root), shell=False,
                                capture_output=True, text=True,
                                encoding="utf-8", env=env)
        if result.returncode != 0:
            return False
    return True


def test_sessions_are_isolated_and_replay_events(server, tmp_path):
    srv, info, _state = server
    root_a = tmp_path / "a"
    root_b = tmp_path / "b"
    root_a.mkdir()
    root_b.mkdir()
    token = info["token"]
    code, a = _request(info, "POST", "/v1/sessions",
                       {"root": str(root_a), "client_id": "editor-a"},
                       token=token)
    assert code == 201 and a["state"] == "idle"
    code, b = _request(info, "POST", "/v1/sessions",
                       {"root": str(root_b), "client_id": "editor-b"},
                       token=token)
    assert code == 201
    assert a["session_id"] != b["session_id"]
    code, listed = _request(info, "GET", "/v1/sessions", token=token)
    assert code == 200
    ids = {s["session_id"] for s in listed["sessions"]}
    assert {a["session_id"], b["session_id"]} <= ids
    # The daemon's own registry keeps the two contexts apart.
    sa = srv.get_session(a["session_id"])
    sb = srv.get_session(b["session_id"])
    assert sa.ctx is not sb.ctx
    assert sa.ctx.root != sb.ctx.root
    assert sa.ctx.event_bus is not sb.ctx.event_bus
    # SSE-style replay is scoped to the addressed session.
    code, events = _request(
        info, "GET",
        f"/v1/sessions/{a['session_id']}/events?after=0&once=1", token=token)
    assert code == 200
    assert events["session_id"] == a["session_id"]
    assert all(e["session_id"] == a["session_id"]
               for e in events["events"])
    assert any(e["kind"] == "session_created" for e in events["events"])
    # Attaching the same id returns the same session, not a new one.
    code, attached = _request(info, "POST", "/v1/sessions",
                              {"session_id": a["session_id"],
                               "client_id": "editor-2"}, token=token)
    assert code == 200 and attached["session_id"] == a["session_id"]
    assert "editor-2" in attached["attached_clients"]


def test_sse_last_event_id_replays_blackboard_events_non_empty(server, tmp_path):
    """R09 TRAN-1: Last-Event-ID replay (JSON once and streaming SSE) returns
    the ordered, non-empty frames after the cursor for real blackboard events."""
    import urllib.request
    srv, info, _state = server
    root = tmp_path / "sse-replay"
    root.mkdir()
    token = info["token"]
    code, created = _request(info, "POST", "/v1/sessions",
                             {"root": str(root)}, token=token)
    assert code == 201
    sid = created["session_id"]
    ws = srv.get_session(sid)
    cursor = ws.ctx.event_bus.seq
    for i in range(3):
        code, published = _request(
            info, "POST", "/v1/blackboard/publish",
            {"scope": "global", "topic": "sse-test", "payload": {"i": i}},
            token=token)
        assert code == 200 and published.get("ok") is True

    def get_events(path):
        req = urllib.request.Request(
            str(info["url"]).rstrip("/") + path,
            headers={"X-Pedacito-Token": token,
                     "Last-Event-ID": str(cursor)})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=5.0) as resp:
            return int(getattr(resp, "status", 200) or 200), resp.read().decode()

    status, raw = get_events(f"/v1/sessions/{sid}/events?once=1")
    assert status == 200
    payload = json.loads(raw)
    seqs = [e["seq"] for e in payload["events"]]
    assert len(seqs) == 3 and seqs == sorted(seqs)
    assert all(seq > cursor for seq in seqs)
    assert all(e["kind"] == "blackboard_message" for e in payload["events"])

    status, body = get_events(f"/v1/sessions/{sid}/events?timeout=0.25")
    assert status == 200
    frames = [line for line in body.splitlines() if line.startswith("id:")]
    ids = [int(line.split(":", 1)[1].strip()) for line in frames]
    assert ids == seqs
    assert all(seq > cursor for seq in ids)


def test_worktree_session_and_resource_teardown(server, tmp_path):
    srv, info, _state = server
    root = tmp_path / "repo"
    root.mkdir()
    if not _git_repo(root):
        pytest.skip("git is not available")
    code, created = _request(
        info, "POST", "/v1/sessions",
        {"root": str(root), "worktree": "parallel"}, token=info["token"])
    assert code == 201, created
    assert created["worktree_branch"].startswith("pedacito/parallel-")
    ws = srv.get_session(created["session_id"])
    assert Path(created["root"]) != root
    assert Path(created["root"]).is_dir()
    torn: list[str] = []
    ws.ctx.resource_registry.register(
        "custom", "sentinel", lambda: torn.append("closed"))
    code, _ = _request(info, "DELETE",
                       f"/v1/sessions/{created['session_id']}",
                       token=info["token"])
    assert code == 200
    assert torn == ["closed"]
    assert ws.state == "closed"
    code, listed = _request(info, "GET", "/v1/sessions", token=info["token"])
    assert created["session_id"] not in {
        s["session_id"] for s in listed["sessions"]}


def test_background_worktree_run_edits_only_the_worktree(server, tmp_path):
    """BUG-001 regression: a background worktree run must resolve its index and
    edit engine against the worktree root, never the primary working tree."""
    srv, info, _state = server
    root = tmp_path / "repo"
    root.mkdir()
    if not _git_repo(root):
        pytest.skip("git is not available")

    def runner(ctx, task, apply_):
        # The agent resolves every relative path against `ctx.idx.root`; mimic
        # that exact path so the test fails if the index is not re-rooted.
        target = Path(ctx.idx.root) / "README.md"
        target.write_text("edited in worktree\n", encoding="utf-8")
        return {"reply": "done", "changed_files": ["README.md"]}

    srv._runner = runner
    code, created = _request(
        info, "POST", "/v1/sessions",
        {"root": str(root), "worktree": "iso", "background": True},
        token=info["token"])
    assert code == 201, created
    sid = created["session_id"]
    worktree_root = Path(created["root"])
    assert worktree_root != root
    # The warm index must be re-rooted onto the worktree (the BUG-001 cause).
    ws = srv.get_session(sid)
    assert ws.ctx.idx is not None
    assert Path(ws.ctx.idx.root).resolve() == worktree_root.resolve()
    assert Path(ws.ctx.idx.root).resolve() != root.resolve()

    code, body = _request(info, "POST", f"/v1/sessions/{sid}/prompt",
                          {"task": "edit readme", "background": True},
                          token=info["token"])
    assert code == 202
    deadline = time.time() + 5
    while time.time() < deadline:
        if srv.get_session(sid).state == "done":
            break
        time.sleep(0.02)
    assert srv.get_session(sid).state == "done"
    assert srv.get_session(sid).changed_files == ["README.md"]
    # The worktree was modified; the primary tree is 100% clean.
    assert (worktree_root / "README.md").read_text(encoding="utf-8") \
        == "edited in worktree\n"
    assert (root / "README.md").read_text(encoding="utf-8") == "init\n"
    # The diff endpoint computes against the worktree and reports the change.
    code, diff_body = _request(info, "GET", f"/v1/sessions/{sid}/diff",
                               token=info["token"])
    assert code == 200
    assert diff_body["changed_files"] == ["README.md"]
    assert "edited in worktree" in diff_body["diff"]


def test_permission_and_review_decisions_route_to_the_session(server, tmp_path):
    srv, info, _state = server
    root = tmp_path / "p"
    root.mkdir()
    code, created = _request(info, "POST", "/v1/sessions",
                             {"root": str(root)}, token=info["token"])
    ws = srv.get_session(created["session_id"])
    broker = ws.ctx.permission_broker
    result: dict = {}

    def ask():
        result["answer"] = broker.request({
            "category": "shell", "detail": "pytest -q", "key": "pytest"})

    worker = threading.Thread(target=ask)
    worker.start()
    deadline = time.time() + 3
    while time.time() < deadline and not broker.pending():
        time.sleep(0.01)
    pending = broker.pending()
    assert pending
    code, body = _request(
        info, "POST",
        f"/v1/sessions/{created['session_id']}/permission",
        {"request_id": pending[0]["request_id"], "decision": "allow_once"},
        token=info["token"])
    worker.join(timeout=3)
    assert code == 200 and body["ok"] is True
    assert result["answer"][0] is True

    written: dict = {}

    def writer(files=None, accepted_hunks=None):
        target = root / "a.txt"
        target.write_text("new\n", encoding="utf-8")
        written["path"] = target
        return True, "applied"

    staged = ws.ctx.review_queue.stage(
        task="write a", writer=writer,
        diffs=[review_mod.FileDiff(
            rel="a.txt", rows=[], added=1, removed=0, sha="",
            after_text="new\n", message="")])
    code, body = _request(
        info, "POST", f"/v1/sessions/{created['session_id']}/review",
        {"review_id": staged.review_id, "action": "apply"},
        token=info["token"])
    assert code == 200 and body["ok"] is True
    assert written["path"].read_text(encoding="utf-8") == "new\n"
    # An unknown review id is refused, not silently accepted.
    code, body = _request(
        info, "POST", f"/v1/sessions/{created['session_id']}/review",
        {"review_id": "rev_nope_1", "action": "apply"}, token=info["token"])
    assert code == 409


def test_quiesce_refuses_while_a_prompt_runs(tmp_path):
    state = tmp_path / "state"
    started = threading.Event()
    release = threading.Event()

    def runner(ctx, task, apply_):
        started.set()
        release.wait(5)
        return {"reply": "done"}

    srv = daemon.DaemonServer(state_dir=state, runner=runner)
    info = srv.start()
    try:
        root = tmp_path / "q"
        root.mkdir()
        code, created = _request(info, "POST", "/v1/sessions",
                                 {"root": str(root)}, token=info["token"])
        sid = created["session_id"]
        code, body = _request(
            info, "POST", f"/v1/sessions/{sid}/prompt",
            {"task": "work"}, token=info["token"])
        assert code == 202 and body["state"] == "running"
        assert started.wait(3)
        code, body = _request(info, "POST", "/v1/quiesce",
                              {"root": str(root), "timeout_s": 0.1},
                              token=info["token"])
        assert body["ok"] is False
        assert "active session" in body["reason"]
        release.set()
        deadline = time.time() + 3
        while time.time() < deadline:
            if srv.get_session(sid).state == "idle":
                break
            time.sleep(0.02)
        assert srv.get_session(sid).state == "idle"
        code, body = _request(info, "POST", "/v1/quiesce",
                              {"root": str(root), "timeout_s": 0.5},
                              token=info["token"])
        assert body["ok"] is True
    finally:
        release.set()
        srv.stop()


def test_shutdown_endpoint_stops_and_cleans_discovery(tmp_path):
    state = tmp_path / "shutdown"
    srv = daemon.DaemonServer(state_dir=state)
    info = srv.start()
    code, body = _request(info, "POST", "/v1/shutdown", {},
                          token=info["token"])
    assert code == 202 and body["stopping"] is True
    # Polling the file itself can block its deletion on Windows.
    assert srv._stopped.wait(5)
    assert daemon.read_daemon_info(state) is None
    srv.stop()


def test_cli_daemon_status_is_clean_offline(tmp_path, capsys):
    state = tmp_path / "offline"
    code = cli.main(["daemon", "status", "--json",
                     "--state-dir", str(state)])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["running"] is False
    assert payload["protocol_version"] == "0.5.2"
    code = cli.main(["daemon", "status", "--state-dir", str(state)])
    assert code == 0
    assert "daemon not running" in capsys.readouterr().out


def test_rpc_describe_advertises_protocol_version_and_capabilities(capsys):
    code = cli.main(["rpc", "--describe"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["protocol_version"] == "0.5.2"
    assert payload["capabilities"]["sessions"] is True
    assert rpc.describe()["protocol_version"] == "0.5.2"


# --------------------------------------------------------------------------- #
# ACP/RPC session scoping and protocol handshakes
# --------------------------------------------------------------------------- #
def _fake_rpc_server(out):
    return rpc.RpcServer(
        run=lambda *a, **k: None,
        explain=lambda q: q,
        status=lambda: {"model": "fake"},
        switch=lambda ref, kind: ref,
        output=out)


def test_acp_initialize_advertises_pedacito_meta():
    out = rpc.RpcOut(io.StringIO(), lambda: None)
    bridge = acp.AcpServer(_fake_rpc_server(out),
                           input_stream=io.StringIO(),
                           output_stream=io.StringIO())
    result = bridge._initialize({})
    assert result["protocolVersion"] == 1
    assert result["_meta"]["pedacitoProtocolVersion"] == "0.5.2"
    assert result["_meta"]["capabilities"]["event_seq_replay"] is True
    assert (result["agentCapabilities"]["experimental"]["pedacito"]
            ["protocolVersion"] == "0.5.2")


def test_acp_sessions_clone_cfg_without_cross_session_mutation(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    cfg = Config()
    cfg.profiles = {
        "fast": {"model": "claude-3-5-sonnet"},
        "slow": {"model": "gemini-2.5-pro"},
    }
    cfg.active_profile = "base"
    out = rpc.RpcOut(io.StringIO(), lambda: None)
    bridge = acp.AcpServer(_fake_rpc_server(out), project_root=root,
                           input_stream=io.StringIO(),
                           output_stream=io.StringIO(), base_cfg=cfg)
    one = bridge._session_new({"cwd": str(root), "profile": "fast",
                               "executionMode": "two_phase"})
    two = bridge._session_new({"cwd": str(root), "profile": "slow",
                               "executionMode": "interleaved"})
    ctx_one = bridge._sessions[one["sessionId"]]["ctx"]
    ctx_two = bridge._sessions[two["sessionId"]]["ctx"]
    assert ctx_one is not ctx_two
    assert ctx_one.cfg is not ctx_two.cfg
    assert ctx_one.cfg.active_profile == "fast"
    assert ctx_two.cfg.active_profile == "slow"
    assert ctx_one.cfg.execution_mode == "two_phase"
    assert ctx_two.cfg.execution_mode == "interleaved"
    # The process-global config stays untouched.
    assert cfg.active_profile == "base"
    assert ctx_one.event_bus.session_id == one["sessionId"]
    assert ctx_two.event_bus.session_id == two["sessionId"]


def test_acp_session_new_refuses_cwd_outside_the_bound_root(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    out = rpc.RpcOut(io.StringIO(), lambda: None)
    bridge = acp.AcpServer(_fake_rpc_server(out), project_root=root,
                           input_stream=io.StringIO(),
                           output_stream=io.StringIO())
    with pytest.raises(acp.AcpError) as err:
        bridge._session_new({"cwd": str(outside)})
    assert err.value.code == -32002
    # The bound root itself remains valid.
    result = bridge._session_new({"cwd": str(root)})
    assert result["sessionId"]


def test_rpc_hello_and_status_include_protocol_version():
    out = rpc.RpcOut(io.StringIO(), lambda: None)
    srv = _fake_rpc_server(out)
    hello = srv.dispatch({"id": 1, "method": "hello"})
    assert hello["result"]["protocol_version"] == "0.5.2"
    assert hello["result"]["capabilities"]["permission_session_keyed"] is True
    status = srv.dispatch({"id": 2, "method": "status"})
    assert status["result"]["protocol_version"] == "0.5.2"
    assert "capabilities" in status["result"]


def test_non_ascii_bearer_and_token_headers_return_401(server):
    srv, info, _state = server
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    for headers in ({"X-Pedacito-Token": "caf\u00e9-token"},
                    {"Authorization": "Bearer caf\u00e9-token"}):
        req = urllib.request.Request(
            str(info["url"]).rstrip("/") + "/v1/health",
            headers={"Accept": "application/json", **headers},
            method="GET")
        try:
            with opener.open(req, timeout=4.0) as response:
                status = int(getattr(response, "status", 200) or 200)
                payload = json.loads(response.read().decode("utf-8") or "{}")
        except urllib.error.HTTPError as exc:
            status = int(exc.code)
            payload = json.loads(exc.read().decode("utf-8") or "{}")
        assert status == 401, (headers, status, payload)
        assert payload.get("error") == "unauthorized"


def test_daemon_steer_visible_in_control_and_diff_has_fallback_sample(
        server, tmp_path):
    """R09 TRAN-2: a queued steer is visible in the control snapshot/events,
    and GET /diff returns a non-empty unified sample even without git."""
    srv, info, _state = server
    root = tmp_path / "ops"
    root.mkdir()
    token = info["token"]
    started = threading.Event()
    release = threading.Event()

    def runner(ctx, task, apply_):
        started.set()
        release.wait(5)
        (Path(ctx.root) / "app.py").write_text("LIMIT = 35\n", encoding="utf-8")
        return {"reply": "done", "changed_files": ["app.py"]}

    srv._runner = runner
    code, created = _request(info, "POST", "/v1/sessions",
                             {"root": str(root)}, token=token)
    assert code == 201
    sid = created["session_id"]
    code, prompt = _request(
        info, "POST", f"/v1/sessions/{sid}/prompt",
        {"task": "edit app.py", "background": True}, token=token)
    assert code == 202
    assert started.wait(3)

    code, steer = _request(
        info, "POST", f"/v1/sessions/{sid}/steer",
        {"message": "keep LIMIT focused"}, token=token)
    assert code == 200 and steer["queued"] is True

    code, snapshot = _request(
        info, "GET", f"/v1/sessions/{sid}/control", token=token)
    assert code == 200
    control = snapshot["control"]
    assert "keep LIMIT focused" in control["queued_steering"]
    assert control["pending_steering_count"] >= 1
    assert control["steering"]["pending"] >= 1

    code, events = _request(
        info, "GET", f"/v1/sessions/{sid}/events?after=0&once=1",
        token=token)
    assert code == 200
    assert any(e.get("kind") == "steer_queued"
               and "keep LIMIT focused" in str(e.get("note") or "")
               for e in events["events"])

    release.set()
    deadline = time.time() + 5
    while time.time() < deadline:
        if srv.get_session(sid).state == "done":
            break
        time.sleep(0.02)
    assert srv.get_session(sid).state == "done"

    code, diff_body = _request(
        info, "GET", f"/v1/sessions/{sid}/diff", token=token)
    assert code == 200
    assert diff_body["changed_files"] == ["app.py"]
    assert diff_body["diff"].strip()
    assert "app.py" in diff_body["diff"]
    assert "+LIMIT = 35" in diff_body["diff"]


def test_daemon_sessions_survive_restart_with_history_and_reviews(
        tmp_path, capsys):
    """R13/R15 F1+F2: daemon sessions survive stop/restart in history and
    staged reviews recover as pending, revalidated proposals (never an
    auto-applied grant or resurrected terminal decision)."""
    from pedacito import session_store

    state = tmp_path / "state"
    root = tmp_path / "proj"
    root.mkdir()
    (root / "a.py").write_text("x = 1\n", encoding="utf-8")
    calls: list[str] = []

    def runner(ctx, task, apply_):
        calls.append(str(task))
        return {
            "reply": "history reply",
            "changed_files": [],
            "tokens": {"prompt": 12, "completion": 5},
        }

    srv = daemon.DaemonServer(state_dir=state, runner=runner)
    info = srv.start()
    token = info["token"]
    try:
        code, created = _request(
            info, "POST", "/v1/sessions", {"root": str(root)}, token=token)
        assert code == 201, created
        sid = created["session_id"]
        code, second = _request(
            info, "POST", "/v1/sessions", {"root": str(root)}, token=token)
        assert code == 201, second
        sid2 = second["session_id"]
        code, prompt = _request(
            info, "POST", f"/v1/sessions/{sid}/prompt",
            {"task": "record history", "background": True}, token=token)
        assert code == 202, prompt
        deadline = time.time() + 5
        while time.time() < deadline:
            if srv.get_session(sid).state == "done":
                break
            time.sleep(0.02)
        assert srv.get_session(sid).state == "done"
        ws = srv.get_session(sid)
        rows, added, removed, hunks = review_mod.build_diff(
            "x = 1\n", "x = 2\n")
        fd = review_mod.FileDiff(
            "a.py", rows, added, removed, review_mod._sha("x = 1\n"),
            "x = 2\n", "edit", hunks=hunks, before_text="x = 1\n")
        staged = ws.ctx.review_queue.stage(
            task="staged change", diffs=[fd],
            writer=lambda: review_mod.write_files(root, [fd], None))
        rejected = ws.ctx.review_queue.stage(
            task="rejected change", diffs=[fd],
            writer=lambda: review_mod.write_files(root, [fd], None))
        ok, _detail = ws.ctx.review_queue.decide(
            rejected.review_id, "reject")
        assert ok
        srv.stop()
    finally:
        try:
            srv.stop(drain_timeout_s=0.2)
        except Exception:
            pass

    # A fresh daemon process on the same state dir restores both sessions.
    srv2 = daemon.DaemonServer(state_dir=state, runner=runner)
    info2 = srv2.start()
    token2 = info2["token"]
    try:
        code, listed = _request(info2, "GET", "/v1/sessions", token=token2)
        assert code == 200
        ids = {s["session_id"] for s in listed["sessions"]}
        assert {sid, sid2} <= ids
        code, meta = _request(
            info2, "GET", f"/v1/sessions/{sid}", token=token2)
        assert code == 200, meta
        assert meta["task"] == "record history"
        assert meta["tokens"]["prompt"] == 12
        assert meta["tokens"]["completion"] == 5
        code, meta2 = _request(
            info2, "GET", f"/v1/sessions/{sid2}", token=token2)
        assert code == 200, meta2
        # Project history (SessionStore + `pdc history --json`) survives.
        with session_store.SessionStore(root, read_only=True) as store:
            record = store.get_session(sid)
            assert record is not None and record.mode == "daemon"
            turns = [t.content for t in store.lineage(sid)]
            assert "record history" in turns
            assert "history reply" in turns
        capsys.readouterr()
        assert cli.main(["history", root.as_posix(), "--json"]) == 0
        history = json.loads(capsys.readouterr().out)
        assert any(row.get("kind") == "session"
                   and row.get("id") == sid
                   for row in history["timeline"])
        # The pending staged review is recoverable via the SAME session id,
        # while the rejected decision is not resurrected and nothing was
        # written before an explicit apply.
        assert (root / "a.py").read_text(encoding="utf-8") == "x = 1\n"
        assert meta["pending_review_ids"] == [staged.review_id]
        assert rejected.review_id not in meta["pending_review_ids"]
        code, snap = _request(
            info2, "GET", f"/v1/sessions/{sid}/control", token=token2)
        assert code == 200
        assert snap["control"]["pending_review_ids"] == [staged.review_id]
        code, applied = _request(
            info2, "POST", f"/v1/sessions/{sid}/review",
            {"review_id": staged.review_id, "action": "apply"},
            token=token2)
        assert code == 200 and applied["ok"] is True, applied
        assert (root / "a.py").read_text(encoding="utf-8") == "x = 2\n"
        # A fresh stage after restart gets a fresh id (no collision with the
        # recovered/terminal durable history) and remains a pending proposal.
        rows2, added2, removed2, hunks2 = review_mod.build_diff(
            "x = 2\n", "x = 3\n")
        fd2 = review_mod.FileDiff(
            "a.py", rows2, added2, removed2, review_mod._sha("x = 2\n"),
            "x = 3\n", "edit", hunks=hunks2, before_text="x = 2\n")
        fresh = srv2.get_session(sid).ctx.review_queue.stage(
            task="fresh after restart", diffs=[fd2],
            writer=lambda: review_mod.write_files(root, [fd2], None))
        assert fresh.review_id not in {
            staged.review_id, rejected.review_id}
        with session_store.SessionStore(root, read_only=True) as store:
            row = store.get_staged_review(sid, fresh.review_id)
        assert row is not None and row["status"] == "pending"
    finally:
        srv2.stop()


def test_idle_state_not_visible_before_finished_worker_is_pruned(
        tmp_path, monkeypatch):
    """A prompt immediately after state=idle must never get 409 busy.

    Regression: the worker exposed idle/done before its finally block pruned
    the finished thread from ws.workers, so admission saw state=idle while a
    worker was still listed and returned 409 "session is busy".
    """
    state = tmp_path / "state"
    root = tmp_path / "p"
    root.mkdir()
    entered = threading.Event()
    release = threading.Event()
    armed = threading.Event()

    def runner(ctx, task, apply_):
        return {"reply": "done"}

    srv = daemon.DaemonServer(state_dir=state, runner=runner)
    original = srv._persist_durable_session

    def slow_terminal_persist(ws):
        if (armed.is_set()
                and str(getattr(ws, "state", "") or "") in
                ("idle", "done", "failed", "cancelled")
                and not entered.is_set()):
            entered.set()
            release.wait(5)
        original(ws)

    monkeypatch.setattr(srv, "_persist_durable_session",
                        slow_terminal_persist)
    info = srv.start()
    result: dict = {}
    try:
        code, created = _request(info, "POST", "/v1/sessions",
                                 {"root": str(root)}, token=info["token"])
        assert code == 201, created
        sid = created["session_id"]
        armed.set()
        code, reply = _request(
            info, "POST", f"/v1/sessions/{sid}/prompt",
            {"task": "first"}, token=info["token"])
        assert code == 202, reply
        assert entered.wait(5), "terminal persist did not start"

        def follow_up():
            deadline = time.time() + 5
            while time.time() < deadline:
                status, snap = _request(
                    info, "GET", f"/v1/sessions/{sid}", token=info["token"])
                if status == 200 and snap.get("state") == "idle":
                    result["prompt"] = _request(
                        info, "POST", f"/v1/sessions/{sid}/prompt",
                        {"task": "second"}, token=info["token"])
                    return
                time.sleep(0.01)
            result["timeout"] = True

        follower = threading.Thread(target=follow_up, daemon=True)
        follower.start()
        time.sleep(0.15)
        release.set()
        follower.join(timeout=5)
        assert not follower.is_alive()
        assert "timeout" not in result, result
        code, reply = result["prompt"]
        assert code == 202, reply
    finally:
        release.set()
        srv.stop()
