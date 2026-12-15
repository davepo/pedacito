"""WP-9202.1 real-boundary regression tests:

(a) MCP Authorization / Bearer secret redaction over real HTTP /api/mcp/servers & /api/settings (R11-NEW-01).
(b) Mid-session managed_policy.toml & trusted policy.toml revalidation (mtime+size+hash, fail-closed on parse/permission error) + run/pause/resume grant clearing across GUI, TUI, CLI, daemon, and ACP (W074).
(c) Write-escalation "Allow for Session" across two files in the same session without re-prompting until policy narrows or session resets (R1-NEW-04).
(d) Real CLI plain-text stdout secret canary redaction (pdc ask --print, streaming SSE chunks, --apply prose) matching persisted logs without corrupting normal output (R6-NEW-06).
"""
from __future__ import annotations

import http.client
import json
import os
import queue
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import (  # noqa: E402
    acp,
    cli,
    config as config_mod,
    config_editor,
    daemon,
    mcp,
    policy as policy_mod,
    rpc,
    safety,
    security,
    session_ctx,
    team_policy,
)
from pedacito.config import Config  # noqa: E402
from pedacito.gui import core, jobs, server, settings_api  # noqa: E402
from pedacito.local_server import LocalHTTPServer  # noqa: E402
from pedacito.llm.errors import RateLimitPausedError  # noqa: E402
from pedacito.tools import execution as exec_tools  # noqa: E402
from pedacito.tui import TuiSession  # noqa: E402


# ---------------------------------------------------------------------------
# Helpers & fixtures
# ---------------------------------------------------------------------------

class _GuiHttpClient:
    def __init__(self, port: int) -> None:
        self.port = port

    def get_raw(self, path: str) -> tuple[int, bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        conn.request("GET", path)
        resp = conn.getresponse()
        body = resp.read()
        conn.close()
        return resp.status, body

    def get_json(self, path: str) -> tuple[int, dict]:
        status, raw = self.get_raw(path)
        return status, json.loads(raw.decode("utf-8"))

    def post_json(self, path: str, body: dict) -> tuple[int, dict]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        conn.request(
            "POST",
            path,
            body=json.dumps(body),
            headers={"Content-Type": "application/json"},
        )
        resp = conn.getresponse()
        raw = resp.read()
        conn.close()
        return resp.status, json.loads(raw.decode("utf-8"))


def _reset_gui_state(tmp_path: Path) -> None:
    try:
        core.STATE.bus.close()
    except Exception:
        pass
    core.STATE.__init__()
    with core.STATE.lock:
        core.STATE.job = None
        core.STATE.review = None
        core.STATE.messages = []
        core.STATE.threads = {}
        core.STATE.thread_id = ""


@pytest.fixture
def isolated_env(tmp_path, monkeypatch):
    cfg_path = tmp_path / "cfg" / "config.toml"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    managed_path = tmp_path / "managed_policy.toml"
    trust_path = tmp_path / "cfg" / "trusted.json"

    monkeypatch.setattr(config_mod, "USER_CONFIG", cfg_path)
    monkeypatch.setattr(core, "USER_CONFIG", cfg_path)
    monkeypatch.setattr(settings_api, "USER_CONFIG", cfg_path)
    monkeypatch.setattr(core, "RECENT_FILE", tmp_path / "cfg" / "gui_recent.json")
    monkeypatch.setattr(config_mod, "_trust_path", lambda: trust_path)
    monkeypatch.setattr(team_policy, "system_managed_policy_path",
                        lambda: tmp_path / "nonexistent_etc_managed.toml")
    monkeypatch.setenv("PEDACITO_MANAGED_POLICY", str(managed_path))
    monkeypatch.setenv("PEDACITO_CHECK_FOR_UPDATES", "false")
    yield {
        "tmp": tmp_path,
        "cfg_path": cfg_path,
        "managed_path": managed_path,
        "trust_path": trust_path,
    }
    security.install_permission_hook(None)
    mcp.close_all()


@pytest.fixture
def live_gui(isolated_env):
    tmp_path = isolated_env["tmp"]
    _reset_gui_state(tmp_path)
    srv = server.create_server(0)
    t = threading.Thread(
        target=srv.serve_forever,
        kwargs={"poll_interval": 0.02},
        daemon=True,
        name="pedacito-gui-wp9202a",
    )
    t.start()
    core.install_runner()
    core.install_permission_broker()
    client = _GuiHttpClient(srv.server_address[1])
    try:
        yield client, isolated_env
    finally:
        core.STATE.bus.close()
        srv.shutdown()
        srv.server_close()
        core.uninstall_permission_broker()
        core.uninstall_runner()
        t.join(5)
        _reset_gui_state(tmp_path)


# ---------------------------------------------------------------------------
# (a) R11-NEW-01: Real HTTP /api/mcp/servers & /api/settings redaction
# ---------------------------------------------------------------------------

def test_mcp_authorization_bearer_redacted_over_real_http_api(live_gui):
    client, env = live_gui
    canary = "sk-secret-mcp-canary-99887766554433"
    opaque_bearer = "opaque-bearer-token-xyz123"
    env["cfg_path"].write_text(
        '[universal]\nvram_gb = 8\n\n'
        '[mcp_servers.remote]\n'
        'url = "http://127.0.0.1:18761/mcp"\n'
        f'env = {{ Authorization = "Bearer {canary}", '
        f'X_CUSTOM = "Bearer {opaque_bearer}", LOG_LEVEL = "info" }}\n'
        'enabled = false\n',
        encoding="utf-8",
    )

    # Direct unit assertions on config_editor helpers
    assert config_editor.is_secret_env_entry("Authorization", f"Bearer {canary}") is True
    assert config_editor.is_secret_env_entry("authorization", "opaque") is True
    assert config_editor.is_secret_env_entry("X_CUSTOM", f"Bearer {opaque_bearer}") is True
    assert config_editor.is_secret_env_entry("LOG_LEVEL", "info") is False

    # Real HTTP GET /api/mcp/servers
    status, mcp_raw = client.get_raw("/api/mcp/servers")
    assert status == 200
    mcp_text = mcp_raw.decode("utf-8")
    assert canary not in mcp_text
    assert opaque_bearer not in mcp_text
    mcp_data = json.loads(mcp_text)
    srv = next(s for s in mcp_data["servers"] if s["name"] == "remote")
    assert srv["env"]["Authorization"] == config_editor.REDACTED_SECRET
    assert srv["env"]["X_CUSTOM"] == config_editor.REDACTED_SECRET
    assert srv["env"]["LOG_LEVEL"] == "info"

    # Real HTTP GET /api/settings
    status, settings_raw = client.get_raw("/api/settings")
    assert status == 200
    settings_text = settings_raw.decode("utf-8")
    assert canary not in settings_text
    assert opaque_bearer not in settings_text
    settings_data = json.loads(settings_text)
    user_info = settings_data["user"]
    assert canary not in user_info["text"]
    assert opaque_bearer not in user_info["text"]
    srv_env = user_info["settings"]["mcp_servers"]["remote"]["env"]
    assert srv_env["Authorization"] == config_editor.REDACTED_SECRET
    assert srv_env["X_CUSTOM"] == config_editor.REDACTED_SECRET
    assert srv_env["LOG_LEVEL"] == "info"

    # Saving back with masked sentinel restores original stored secret on disk
    st, saved = client.post_json("/api/mcp/servers", {
        "name": "remote",
        "transport": "http",
        "url": "http://127.0.0.1:18761/mcp",
        "enabled": False,
        "trusted": True,
        "env": {
            "Authorization": config_editor.REDACTED_SECRET,
            "X_CUSTOM": config_editor.REDACTED_SECRET,
            "LOG_LEVEL": "debug",
        },
        "file": "user",
    })
    assert st == 200 and saved["ok"]
    on_disk = env["cfg_path"].read_text(encoding="utf-8")
    assert canary in on_disk
    assert opaque_bearer in on_disk


# ---------------------------------------------------------------------------
# (b) W074: PolicyEngine reload (mtime+size+hash, fail-closed) + Daemon + ACP
# ---------------------------------------------------------------------------

def test_policy_engine_revalidates_managed_and_trusted_policy_and_fails_closed(
    isolated_env,
):
    tmp_path = isolated_env["tmp"]
    managed_path = isolated_env["managed_path"]
    proj = tmp_path / "proj"
    (proj / ".pedacito").mkdir(parents=True)
    proj_policy = proj / ".pedacito" / "policy.toml"
    proj_policy.write_text('[policy]\npermission_mode = "workspace-write"\n',
                           encoding="utf-8")
    config_mod.trust_project(proj_policy)

    cfg = Config()
    cfg.permission_mode = "workspace-write"
    cfg.approval_policy = "ask"

    managed_path.write_text('[capabilities]\nallow_write = true\n',
                            encoding="utf-8")
    eng = policy_mod.PolicyEngine(cfg, root=proj)
    assert eng.evaluate("write", "app.py").decision == "allow"

    # Tighten managed policy in place -> immediate deny without reconstructing engine
    managed_path.write_text('[capabilities]\nallow_write = false\n',
                            encoding="utf-8")
    d_narrow = eng.evaluate("write", "app.py")
    assert d_narrow.decision == "deny"
    assert d_narrow.matched_rule == "managed_policy:capability"

    # Same-second/same-size overwrite must also be caught via content hash
    managed_path.write_text('[capabilities]\nallow_write = true \n',
                            encoding="utf-8")
    assert eng.evaluate("write", "app.py").decision == "allow"

    # Corrupt managed_policy.toml -> fail-closed
    managed_path.write_text('[capabilities\nbroken toml !!!', encoding="utf-8")
    d_corrupt = eng.evaluate("write", "app.py")
    assert d_corrupt.decision == "deny"
    assert "schema_error" in d_corrupt.matched_rule

    # Permission error on managed_policy.toml -> fail-closed (skip if root
    # or on Windows where chmod 0o000 does not block the owner's read)
    if os.name != "nt" and getattr(os, "geteuid", lambda: -1)() != 0:
        managed_path.write_text('[capabilities]\nallow_write = true\n',
                                encoding="utf-8")
        assert eng.evaluate("write", "app.py").decision == "allow"
        os.chmod(managed_path, 0o000)
        try:
            d_perm = eng.evaluate("write", "app.py")
            assert d_perm.decision == "deny"
            assert "schema_error" in d_perm.matched_rule
        finally:
            os.chmod(managed_path, 0o644)

    # Trusted project policy tightened mid-session -> deny
    managed_path.write_text('[capabilities]\nallow_write = true\n',
                            encoding="utf-8")
    proj_policy.write_text(
        '[policy]\npermission_mode = "workspace-write"\n'
        '[paths]\ndeny = ["secret.py"]\n',
        encoding="utf-8",
    )
    config_mod.trust_project(proj_policy)
    assert eng.evaluate("write", "secret.py").decision == "deny"
    assert eng.evaluate("write", "app.py").decision == "allow"

    # Corrupt trusted project policy -> fail-closed
    proj_policy.write_text('[paths\nbroken = [', encoding="utf-8")
    config_mod.trust_project(proj_policy)
    d_proj_bad = eng.evaluate("write", "app.py")
    assert d_proj_bad.decision == "deny"
    assert "schema_error" in d_proj_bad.matched_rule


def test_daemon_mid_session_policy_narrowing_and_run_pause_grant_clearing(
    isolated_env,
):
    tmp_path = isolated_env["tmp"]
    managed_path = isolated_env["managed_path"]
    proj = tmp_path / "daemon_proj"
    proj.mkdir()
    (proj / "app.py").write_text("LIMIT = 10\n", encoding="utf-8")

    managed_path.write_text('[capabilities]\nallow_write = true\n',
                            encoding="utf-8")
    decisions: list[str] = []
    prompts_seen: list[str] = []

    def runner(ctx, task: str, apply_: bool, pins):
        pol_d = policy_mod.enforce(ctx.cfg, "write", "app.py", root=ctx.root)
        if pol_d is not None and pol_d.decision == "deny":
            return {"reply": f"DENIED:{pol_d.matched_rule}", "changed_files": []}
        if "run_cmd" in task:
            ok, _msg = security.request_permission(
                security.CAT_SHELL, "run pytest", detail="pytest -q",
                key="pytest -q", project_root=str(ctx.root),
            )
            return {"reply": f"CMD:{ok}", "changed_files": []}
        (ctx.root / "app.py").write_text(f"LIMIT = {len(task)}\n",
                                         encoding="utf-8")
        return {"reply": "WROTE", "changed_files": ["app.py"]}

    d = daemon.DaemonServer(
        state_dir=tmp_path / "daemon_state",
        runner=runner,
    )
    ws = d.create_session(proj, permission_mode="accept-edits")
    broker = ws.ctx.permission_broker
    assert broker is not None

    def auto_responder(req):
        prompts_seen.append(req.request_id)
        dec = decisions.pop(0) if decisions else "deny"
        if dec == "allow_run":
            broker._run_grants.add((req.category, req.key))
        elif dec == "allow_session":
            broker._session_grants.add((req.category, req.key))
        return (dec != "deny", "")

    # Use broker's real request/decide queue by deciding from a background helper
    def run_prompt_and_decide(task: str, decision: str | None = None):
        if decision is not None:
            def _decider():
                deadline = time.time() + 5.0
                while time.time() < deadline:
                    pend = broker.pending()
                    if pend:
                        prompts_seen.append(pend[0]["request_id"])
                        broker.decide(ws.session_id, pend[0]["request_id"], decision)
                        return
                    time.sleep(0.01)
            threading.Thread(target=_decider, daemon=True).start()
        d._prompt_worker(ws.session_id, task, True)

    # 1) Prompt 1 writes successfully under initial policy
    run_prompt_and_decide("write1")
    assert (proj / "app.py").read_text(encoding="utf-8") == "LIMIT = 6\n"

    # 2) Run-scoped grant (`allow_run`) works during run, cleared on run end
    run_prompt_and_decide("run_cmd 1", decision="allow_run")
    assert len(prompts_seen) == 1
    # Second prompt MUST re-prompt because run-scoped grant was cleared at run end
    run_prompt_and_decide("run_cmd 2", decision="allow_session")
    assert len(prompts_seen) == 2

    # 3) Session-scoped grant (`allow_session`) survives into next prompt when policy unchanged
    run_prompt_and_decide("run_cmd 3")
    assert len(prompts_seen) == 2  # no new prompt

    # 4) Pause/resume clears run grants and revalidates policy
    with broker._lock:
        broker._run_grants.add((security.CAT_SHELL, "temp-run-key"))
    d._park_for_rate_limit(
        ws, RateLimitPausedError("429", provider="p", retry_after_s=1.0),
        "paused", True, parked_worker=False,
    )
    assert (security.CAT_SHELL, "temp-run-key") not in broker._run_grants

    # 5) Tighten managed_policy.toml mid-session -> write DENIED & session grants EXPIRED
    managed_path.write_text(
        '[capabilities]\nallow_write = false\n'
        '[policy]\npermission_mode = "plan"\n',
        encoding="utf-8",
    )
    run_prompt_and_decide("write2")
    assert (proj / "app.py").read_text(encoding="utf-8") == "LIMIT = 6\n"  # unchanged!
    assert broker._session_grants == set()

    # 6) Corrupt managed_policy.toml -> fail-closed
    managed_path.write_text('[capabilities\nbad', encoding="utf-8")
    assert ws.ctx.policy.evaluate("write", "app.py").decision == "deny"
    d.close_session(ws.session_id)


def test_acp_mid_session_policy_narrowing_and_run_grant_clearing(isolated_env):
    tmp_path = isolated_env["tmp"]
    managed_path = isolated_env["managed_path"]
    proj = tmp_path / "acp_proj"
    proj.mkdir()
    managed_path.write_text('[capabilities]\nallow_write = true\n',
                            encoding="utf-8")

    cfg = Config()
    cfg.permission_mode = "accept-edits"

    class _LineIn:
        def __init__(self) -> None:
            self.q: "queue.Queue[str]" = queue.Queue()

        def feed(self, obj: dict) -> None:
            self.q.put(json.dumps(obj) + "\n")

        def close(self) -> None:
            self.q.put("")

        def readline(self, _n: int = -1) -> str:
            return self.q.get()

    class _LineOut:
        def __init__(self) -> None:
            self.frames: list[dict] = []
            self.lock = threading.Lock()

        def write(self, s: str) -> None:
            with self.lock:
                for line in s.splitlines():
                    if line.strip():
                        self.frames.append(json.loads(line))

        def flush(self) -> None:
            pass

        def close(self) -> None:
            pass

    observed_decisions: list[str] = []

    import io
    from types import SimpleNamespace

    def run_fn(task: str, apply: bool = False, refine=None, plan=None):
        d = policy_mod.enforce(cfg, "write", "app.py", root=proj)
        if d is not None and d.decision == "deny":
            observed_decisions.append(f"deny:{d.matched_rule}")
            return SimpleNamespace(
                reply=f"DENIED:{d.matched_rule}", applied=False,
                results=[], blockers=[], steps=[], tests_ok=None, ok=False,
                stats={"calls": 1, "prompt_tokens": 1, "completion_tokens": 1,
                       "cost": 0.0, "seconds": 0.01, "session": "s-acp"},
            )
        observed_decisions.append("allow")
        return SimpleNamespace(
            reply="OK", applied=bool(apply),
            results=[], blockers=[], steps=[], tests_ok=None, ok=True,
            stats={"calls": 1, "prompt_tokens": 1, "completion_tokens": 1,
                   "cost": 0.0, "seconds": 0.01, "session": "s-acp"},
        )

    in_stream = _LineIn()
    out_stream = _LineOut()
    rpc_srv = rpc.RpcServer(
        run=run_fn,
        explain=lambda q: f"about {q}",
        status=lambda: {"model": "fake"},
        switch=lambda r, k: r,
        output=rpc.RpcOut(io.StringIO()),
        permission_timeout=5.0,
    )
    bridge = acp.AcpServer(
        rpc_srv,
        base_cfg=cfg,
        input_stream=in_stream,
        output_stream=out_stream,
        project_root=proj,
    )

    in_stream.feed({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                    "params": {"protocolVersion": 1}})
    in_stream.feed({"jsonrpc": "2.0", "id": 2, "method": "session/new",
                    "params": {"cwd": str(proj)}})

    # Wait until session/new response arrives
    t = threading.Thread(target=bridge.serve, daemon=True)
    t.start()

    def wait_resp(req_id: int) -> dict:
        deadline = time.time() + 5.0
        while time.time() < deadline:
            with out_stream.lock:
                for f in out_stream.frames:
                    if f.get("id") == req_id:
                        return f
            time.sleep(0.01)
        raise AssertionError(f"timeout waiting for id={req_id}")

    assert wait_resp(1)["result"]["protocolVersion"] == 1
    sid = wait_resp(2)["result"]["sessionId"]

    # Seed run-scoped and session-scoped grants on RpcServer
    with rpc_srv._mu:
        rpc_srv._run_allowed.add((security.CAT_SHELL, "run-only"))
        rpc_srv._allowed.add((security.CAT_SHELL, "sess-keep"))

    # Prompt 1 succeeds under initial policy; run-scoped grant cleared at _finish_prompt
    in_stream.feed({
        "jsonrpc": "2.0", "id": 3, "method": "session/prompt",
        "params": {"sessionId": sid, "apply": True,
                   "prompt": [{"type": "text", "text": "first"}]},
    })
    assert wait_resp(3)["result"]["stopReason"] == "end_turn"
    assert observed_decisions[-1] == "allow"
    with rpc_srv._mu:
        assert (security.CAT_SHELL, "run-only") not in rpc_srv._run_allowed
        assert (security.CAT_SHELL, "sess-keep") in rpc_srv._allowed

    # Tighten managed_policy.toml mid-session -> next prompt DENIED & session grants EXPIRED
    managed_path.write_text('[capabilities]\nallow_write = false\n',
                            encoding="utf-8")
    in_stream.feed({
        "jsonrpc": "2.0", "id": 4, "method": "session/prompt",
        "params": {"sessionId": sid, "apply": True,
                   "prompt": [{"type": "text", "text": "second"}]},
    })
    assert wait_resp(4)["result"]["stopReason"] == "end_turn"
    assert observed_decisions[-1] == "deny:managed_policy:capability"
    with rpc_srv._mu:
        assert rpc_srv._allowed == set()

    in_stream.close()
    t.join(5)


# ---------------------------------------------------------------------------
# (b)+(c) GUI, TUI, CLI, Broker: Allow for Session honesty + policy narrowing
# ---------------------------------------------------------------------------

def test_gui_write_escalation_allow_for_session_and_policy_narrowing(live_gui):
    client, env = live_gui
    proj = env["tmp"] / "gui_proj"
    proj.mkdir()
    (proj / "todo.py").write_text("a = 1\n", encoding="utf-8")
    (proj / "test_todo.py").write_text("b = 2\n", encoding="utf-8")

    cfg = Config()
    cfg.allow_write = False
    cfg.permission_mode = "ask"
    cfg.approval_policy = "ask"
    with core.STATE.lock:
        core.STATE.root = proj
        core.STATE.cfg = cfg

    env["managed_path"].write_text('[capabilities]\nallow_write = true\n',
                                   encoding="utf-8")

    class _Idx:
        def __init__(self, r: Path) -> None:
            self.root = r
            self.files = {"todo.py": [], "test_todo.py": []}

    idx = _Idx(proj)
    prompts: list[dict] = []

    def decide_when_pending(decision: str):
        deadline = time.time() + 5.0
        while time.time() < deadline:
            st, snap = client.get_json("/api/state")
            assert st == 200
            pend = snap.get("pending_permission")
            if pend:
                prompts.append(pend)
                pst, pbody = client.post_json("/api/permission/decide", {
                    "id": pend["id"],
                    "decision": decision,
                })
                assert pst == 200 and pbody["ok"]
                return
            time.sleep(0.02)
        raise AssertionError("permission modal never appeared")

    # 1) First file write prompts -> user chooses Allow for Session
    t1 = threading.Thread(target=decide_when_pending, args=("allow_session",),
                          daemon=True)
    t1.start()
    res1 = exec_tools.dispatch(
        idx, cfg,
        {"action": "write", "file": "todo.py", "content": "a = 10\n"},
    )
    t1.join(5)
    assert "ERROR:" not in res1
    assert (proj / "todo.py").read_text(encoding="utf-8") == "a = 10\n"
    assert len(prompts) == 1

    # 2) Second DIFFERENT file in the same session MUST NOT re-prompt!
    res2 = exec_tools.dispatch(
        idx, cfg,
        {"action": "write", "file": "test_todo.py", "content": "b = 20\n"},
    )
    assert "ERROR:" not in res2
    assert (proj / "test_todo.py").read_text(encoding="utf-8") == "b = 20\n"
    assert len(prompts) == 1  # zero second prompt!

    # 3) Unrelated escalation (allow_screenshots) MUST still prompt
    t2 = threading.Thread(target=decide_when_pending, args=("deny",), daemon=True)
    t2.start()
    allowed_shot, _msg = security.request_permission(
        security.CAT_MODE_ESCALATION,
        "Allow screenshot",
        detail="screenshot",
        setting_key="allow_screenshots",
        key="allow_screenshots:screenshot:screenshot",
        project_root=str(proj),
    )
    t2.join(5)
    assert allowed_shot is False
    assert len(prompts) == 2

    # 4) Run-scoped grant cleared at end_job() AND rate-limit pause
    with core.STATE.lock:
        core.STATE.run_allow.add((security.CAT_SHELL, "run-only"))
    job = core.STATE.begin_job("task", "test")
    assert job is not None
    core.STATE.end_job(job)
    with core.STATE.lock:
        assert (security.CAT_SHELL, "run-only") not in core.STATE.run_allow

    with core.STATE.lock:
        core.STATE.run_allow.add((security.CAT_SHELL, "pause-key"))
    jobs._clear_state_run_grants(core.STATE)
    with core.STATE.lock:
        assert core.STATE.run_allow == set()

    # 5) Tighten managed_policy.toml -> session grant expires & write DENIED
    env["managed_path"].write_text(
        '[capabilities]\nallow_write = false\n'
        '[policy]\napproval_policy = "never"\n',
        encoding="utf-8",
    )
    res3 = exec_tools.dispatch(
        idx, cfg,
        {"action": "write", "file": "todo.py", "content": "a = 999\n"},
    )
    assert "denied" in res3.lower() or "refused" in res3.lower() or "ERROR" in res3
    assert (proj / "todo.py").read_text(encoding="utf-8") == "a = 10\n"
    with core.STATE.lock:
        assert core.STATE.session_allow == set()


def test_tui_write_escalation_allow_for_session_and_policy_narrowing(
    isolated_env,
):
    tmp_path = isolated_env["tmp"]
    managed_path = isolated_env["managed_path"]
    proj = tmp_path / "tui_proj"
    proj.mkdir()
    (proj / "todo.py").write_text("x = 1\n", encoding="utf-8")
    (proj / "test_todo.py").write_text("y = 2\n", encoding="utf-8")
    managed_path.write_text('[capabilities]\nallow_write = true\n',
                            encoding="utf-8")

    cfg = Config()
    cfg.allow_write = False
    cfg.permission_mode = "ask"
    cfg.approval_policy = "ask"

    import io
    stdin = io.StringIO("s\nn\n")
    stdout = io.StringIO()
    sess = TuiSession(proj, cfg, headless=True, stdin=stdin, stdout=stdout)
    prompts_asked: list[str] = []
    orig_read = sess._read_answer_line

    def tracked_read() -> str:
        prompts_asked.append("prompt")
        return orig_read()

    sess._read_answer_line = tracked_read
    sess.install_permission_handler()
    try:
        # 1) First file write prompts -> user enters 's' (Allow for Session)
        ok1, _ = security.request_permission(
            security.CAT_MODE_ESCALATION,
            "write: todo.py",
            detail="todo.py",
            setting_key="allow_write",
            key="allow_write:write:todo.py",
            project_root=str(proj),
        )
        assert ok1 is True
        assert len(prompts_asked) == 1

        # 2) Second file write in same session does NOT re-prompt
        ok2, _ = security.request_permission(
            security.CAT_MODE_ESCALATION,
            "write: test_todo.py",
            detail="test_todo.py",
            setting_key="allow_write",
            key="allow_write:write:test_todo.py",
            project_root=str(proj),
        )
        assert ok2 is True
        assert len(prompts_asked) == 1

        # 3) Unrelated escalation (allow_screenshots) STILL prompts (denied 'n')
        ok_shot, _ = security.request_permission(
            security.CAT_MODE_ESCALATION,
            "screenshot",
            detail="screenshot",
            setting_key="allow_screenshots",
            key="allow_screenshots:screenshot:screenshot",
            project_root=str(proj),
        )
        assert ok_shot is False
        assert len(prompts_asked) == 2

        # 4) Run-scoped grants cleared on _finish_task & _show_rate_limit_pause
        sess._run_allows.add("run-temp")
        sess._finish_task({"result": None, "error": None, "telemetry": {},
                           "done": True, "cancelled": False})
        assert sess._run_allows == set()

        sess._run_allows.add("pause-temp")
        sess._show_rate_limit_pause(
            RateLimitPausedError("429", provider="p", retry_after_s=1.0))
        assert sess._run_allows == set()

        # 5) Tighten managed_policy.toml -> session grants expire & approval_policy=never denies
        managed_path.write_text(
            '[policy]\napproval_policy = "never"\n'
            '[capabilities]\nallow_write = false\n',
            encoding="utf-8",
        )
        ok3, _ = security.request_permission(
            security.CAT_MODE_ESCALATION,
            "write: todo.py",
            detail="todo.py",
            setting_key="allow_write",
            key="allow_write:write:todo.py",
            project_root=str(proj),
        )
        assert ok3 is False
        assert sess._session_allows == set()
    finally:
        security.install_permission_hook(None)
        sess.close()


def test_session_permission_broker_allow_session_across_files_and_expiry(
    isolated_env,
):
    tmp_path = isolated_env["tmp"]
    managed_path = isolated_env["managed_path"]
    proj = tmp_path / "broker_proj"
    proj.mkdir()
    managed_path.write_text('[capabilities]\nallow_write = true\n',
                            encoding="utf-8")

    cfg = Config()
    cfg.permission_mode = "ask"
    cfg.approval_policy = "ask"
    prompts: list[str] = []

    def responder(req):
        prompts.append(req.detail)
        return True, ""

    broker = security.SessionPermissionBroker(
        "ses-w074", interactive=True, cfg=cfg, root=proj,
    )
    ctx = session_ctx.SessionContext(
        session_id="ses-w074", root=proj, cfg=cfg, permission_broker=broker,
    )

    def decide_async(decision: str):
        def _run():
            deadline = time.time() + 5.0
            while time.time() < deadline:
                pend = broker.pending()
                if pend:
                    prompts.append(pend[0]["detail"])
                    broker.decide("ses-w074", pend[0]["request_id"], decision)
                    return
                time.sleep(0.01)
        t = threading.Thread(target=_run, daemon=True)
        t.start()
        return t

    with session_ctx.use_session(ctx):
        # First file -> allow_session
        t1 = decide_async("allow_session")
        ok1, _ = security.request_permission(
            security.CAT_MODE_ESCALATION,
            "write: todo.py",
            detail="todo.py",
            setting_key="allow_write",
            key="allow_write:write:todo.py",
            project_root=str(proj),
        )
        t1.join(5)
        assert ok1 is True
        assert len(prompts) == 1

        # Clear run grants (simulate run end) -> allow_session MUST survive
        broker.clear_run_grants()

        # Second file -> auto-approved without re-prompting
        ok2, _ = security.request_permission(
            security.CAT_MODE_ESCALATION,
            "write: test_todo.py",
            detail="test_todo.py",
            setting_key="allow_write",
            key="allow_write:write:test_todo.py",
            project_root=str(proj),
        )
        assert ok2 is True
        assert len(prompts) == 1

        # Narrow managed policy -> session grants EXPIRE & approval_policy=never denies
        managed_path.write_text('[policy]\napproval_policy = "never"\n',
                                encoding="utf-8")
        ok3, _ = security.request_permission(
            security.CAT_MODE_ESCALATION,
            "write: todo.py",
            detail="todo.py",
            setting_key="allow_write",
            key="allow_write:write:todo.py",
            project_root=str(proj),
        )
        assert ok3 is False
        assert broker._session_grants == set()


def test_cli_run_grant_clearing_and_policy_narrowing(isolated_env):
    tmp_path = isolated_env["tmp"]
    managed_path = isolated_env["managed_path"]
    proj = tmp_path / "cli_grant_proj"
    proj.mkdir()
    managed_path.write_text('[capabilities]\nallow_write = true\n',
                            encoding="utf-8")

    cfg = Config()
    cfg._root = str(proj)
    broker = security.SessionPermissionBroker(
        "ses-cli", interactive=True, cfg=cfg, root=proj,
    )
    broker._run_grants.add((security.CAT_SHELL, "cli-run-cmd"))
    broker._session_grants.add((security.CAT_SHELL, "cli-sess-cmd"))

    ctx = session_ctx.SessionContext(
        session_id="ses-cli", root=proj, cfg=cfg, permission_broker=broker,
    )
    from pedacito.cli import common as cli_common
    cli_common._CLI_POLICY_FP = None
    with session_ctx.use_session(ctx):
        cli_common._clear_forced_tools(cfg)
        # Run grant cleared on run end; session grant kept while policy unchanged
        assert broker._run_grants == set()
        assert (security.CAT_SHELL, "cli-sess-cmd") in broker._session_grants

        # Tighten managed policy -> session grants cleared
        managed_path.write_text('[capabilities]\nallow_write = false\n',
                                encoding="utf-8")
        cli_common._clear_forced_tools(cfg)
        assert broker._session_grants == set()


# ---------------------------------------------------------------------------
# (d) R6-NEW-06: Real CLI plain-text stdout secret canary redaction
# ---------------------------------------------------------------------------

def test_cli_plaintext_stdout_redacts_secret_canary_matching_logs(
    isolated_env, monkeypatch, capsys,
):
    tmp_path = isolated_env["tmp"]
    proj = tmp_path / "canary_proj"
    proj.mkdir()
    (proj / "app.py").write_text("LIMIT = 10\n", encoding="utf-8")

    canary = "sk-canary-round6-abcdef1234567890"
    normal_prose = "All checks passed: 42 items verified cleanly."

    # Real local loopback OpenAI-compatible HTTP server streaming chunked SSE
    # with the canary split right across two SSE chunks!
    class _Handler(BaseHTTPRequestHandler):
        mode = "stream"

        def log_message(self, format, *args):
            return

        def do_GET(self):
            if self.path.endswith("/models"):
                body = json.dumps({"data": [{"id": "mock-local"}]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            req_raw = self.rfile.read(length) if length else b"{}"
            req = json.loads(req_raw.decode("utf-8"))
            if isinstance(req.get("response_format"), dict):
                reply = json.dumps({
                    "action": "done",
                    "summary": "ready",
                })
                body = json.dumps({
                    "choices": [{"message": {"content": reply},
                                 "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 5, "completion_tokens": 3},
                }).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if _Handler.mode == "apply":
                answer_text = (
                    f"{normal_prose} Observed {canary}.\n\n"
                    "--- FILE: app.py\n"
                    "<<<<<<< SEARCH\nLIMIT = 10\n=======\nLIMIT = 12\n>>>>>>> REPLACE\n"
                )
            else:
                answer_text = f"{normal_prose} Observed {canary}.\n"

            if req.get("stream"):
                # Split right in the middle of the canary!
                mid = answer_text.find("round6-")
                chunks = (
                    [answer_text[:mid], answer_text[mid:]]
                    if mid != -1 else [answer_text]
                )
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                for part in chunks:
                    frame = json.dumps({
                        "choices": [{"delta": {"content": part},
                                     "finish_reason": None}]
                    })
                    self.wfile.write(f"data: {frame}\n\n".encode("utf-8"))
                    self.wfile.flush()
                done_frame = json.dumps({
                    "choices": [{"delta": {}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 8, "completion_tokens": 6},
                })
                self.wfile.write(f"data: {done_frame}\n\n".encode("utf-8"))
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()
                return

            body = json.dumps({
                "choices": [{"message": {"content": answer_text},
                             "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 8, "completion_tokens": 6},
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = LocalHTTPServer(("127.0.0.1", 0), _Handler)
    srv_t = threading.Thread(target=srv.serve_forever, daemon=True)
    srv_t.start()
    base_url = f"http://127.0.0.1:{srv.server_address[1]}/v1"
    isolated_env["cfg_path"].write_text(
        f'[universal]\nbase_url = "{base_url}"\nmodel = "mock-local"\n'
        'vram_gb = 8\ncontext_tokens = 8192\nredact_secrets = true\n'
        'use_model_card = false\nauto_micro_calibrate = false\n'
        'auto_fit = false\nexecution_mode = "two_phase"\n',
        encoding="utf-8",
    )

    try:
        # 1) Plain-text `pdc ask --print` (streaming across chunk boundaries)
        _Handler.mode = "stream"
        rc = cli.main([
            "ask", "--root", str(proj), "--print", "-t", "inspect app.py",
        ])
        assert rc == 0
        cap1 = capsys.readouterr()
        assert canary not in cap1.out
        assert safety._REDACTED in cap1.out
        assert normal_prose in cap1.out

        # Compare against persisted session markdown log redaction
        sessions = sorted((proj / ".pedacito" / "sessions").glob("*.md"))
        assert sessions
        persisted = sessions[-1].read_text(encoding="utf-8")
        assert canary not in persisted
        assert safety._REDACTED in persisted

        # 2) Plain-text `pdc ask --apply` (post-apply prose reply path)
        _Handler.mode = "apply"
        rc2 = cli.main([
            "ask", "--root", str(proj), "--apply", "--no-review",
            "-t", "update LIMIT in app.py",
        ])
        assert rc2 == 0
        cap2 = capsys.readouterr()
        assert canary not in cap2.out
        assert safety._REDACTED in cap2.out
        assert normal_prose in cap2.out
        assert (proj / "app.py").read_text(encoding="utf-8") == "LIMIT = 12\n"
    finally:
        srv.shutdown()
        srv.server_close()
        srv_t.join(5)
