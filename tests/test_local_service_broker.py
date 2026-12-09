"""WP-8502b: `CAT_LOCAL_SERVICE` permission broker category & dynamic sandbox
execution wiring.

Pins the local-service broker contract: the `CAT_LOCAL_SERVICE` registration,
its never-auto-approve posture (under `auto-safe`, `auto-classified`,
`approval_policy="never"`, non-interactive, and active taint), the clean local
service target detector, the loopback-port session tracking, the scoped
external-write bind-mount selection, and the `tool_run` / `start_async_job` /
`proc.run` dynamic sandbox wiring.
"""

from __future__ import annotations

import os
import sys
import threading
import time
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import (  # noqa: E402
    proc,
    sandbox,
    sandbox_win,
    security,
    session_ctx,
    tools,
)
from pedacito.config import Config  # noqa: E402
from pedacito.index import Index  # noqa: E402


def _index(root: Path) -> Index:
    return Index(root, [])


def _request_parks(broker, info: dict, sid: str, timeout: float = 5.0):
    """Run `broker.request(info)` on a worker thread and return
    `(parked, result)`; when it parks, answer `deny` to release the worker."""
    out: dict[str, tuple[bool, str]] = {}

    def run():
        out["res"] = broker.request(info)

    t = threading.Thread(target=run)
    t.start()
    deadline = time.monotonic() + timeout
    while not broker.pending() and time.monotonic() < deadline:
        time.sleep(0.01)
    pending = list(broker.pending())
    if not pending:
        t.join(timeout)
        return False, out.get("res")
    broker.decide(sid, pending[0]["id"], "deny")
    t.join(timeout)
    assert not t.is_alive()
    return True, out["res"]


def _local_service_info() -> dict:
    return {
        "category": security.CAT_LOCAL_SERVICE,
        "key": "local_service:lemonade:13305",
        "detail": "lemonade config set api-key sk-x",
        "risk_level": "low",
        "service_ports": (13305,),
        "service_cli": "lemonade",
    }


# ---------------------------------------------------------------- registration --

def test_local_service_category_registered():
    assert security.CAT_LOCAL_SERVICE == "local_service"
    assert security.CATEGORY_LABELS["local_service"] == "Local Service Access"
    assert security._CATEGORY_CAPABILITY["local_service"] == "local_service"
    assert security.CAT_LOCAL_SERVICE in security.NEVER_AUTO_APPROVE_CATEGORIES
    assert "CAT_LOCAL_SERVICE" in security.__all__
    assert "LOCAL_SERVICE_DENIED_MESSAGE" in security.__all__
    assert "detect_local_service_target" in security.__all__
    assert "active_local_service_ports" in security.__all__
    assert "select_command_external_rw_paths" in security.__all__
    assert "local" in security.LOCAL_SERVICE_DENIED_MESSAGE.lower()


def test_local_service_is_never_auto_approved_category():
    assert security.CAT_LOCAL_SERVICE in security.NEVER_AUTO_APPROVE_CATEGORIES


def test_taint_mutating_capabilities_include_local_service():
    from pedacito import taint
    assert "local_service" in taint._MUTATING_CAPABILITIES


# ------------------------------------------------------- refusal under auto modes --

@pytest.mark.parametrize("policy", ["auto-safe", "auto-classified"])
def test_local_service_never_auto_approved(policy):
    broker = security.SessionPermissionBroker(
        "s", interactive=True, approval_policy=policy, timeout_s=2.0)
    parked, res = _request_parks(broker, _local_service_info(), "s")
    assert parked, f"{policy} auto-approved a local service grant"
    assert res is not None and res[0] is False


def test_local_service_policy_never_denies_immediately():
    broker = security.SessionPermissionBroker(
        "s", interactive=True, approval_policy="never")
    ok, msg = broker.request(_local_service_info())
    assert ok is False
    assert security.DENIED_MESSAGE in msg


def test_local_service_noninteractive_denies():
    broker = security.SessionPermissionBroker("s", interactive=False)
    ok, msg = broker.request({
        "category": security.CAT_LOCAL_SERVICE,
        "key": "port:13305",
        "detail": "curl http://localhost:13305/health",
    })
    assert ok is False
    assert security.DENIED_MESSAGE in msg


def test_local_service_not_auto_approved_under_taint(tmp_path):
    broker = security.SessionPermissionBroker(
        "s", interactive=True, approval_policy="auto-safe", timeout_s=2.0)
    ctx = session_ctx.SessionContext(session_id="s", root=tmp_path,
                                     permission_broker=broker)
    with session_ctx.use_session(ctx):
        ctx.taint.quarantined = True
        parked, res = _request_parks(broker, _local_service_info(), "s")
        assert parked
        assert res is not None and res[0] is False


def test_local_service_cached_grant_refused_under_taint(tmp_path):
    """A cached session grant must never silently auto-approve a local service
    while the turn is taint-quarantined: the request must still reach the human
    prompt instead of short-circuiting on the cached grant."""
    calls = []

    def responder(req):
        calls.append(req)
        return True, ""

    broker = security.SessionPermissionBroker(
        "s", interactive=True, timeout_s=2.0, responder=responder)
    broker._session_grants.add(
        (security.CAT_LOCAL_SERVICE, "local_service:lemonade:13305"))
    ctx = session_ctx.SessionContext(session_id="s", root=tmp_path,
                                     permission_broker=broker)
    with session_ctx.use_session(ctx):
        ctx.taint.quarantined = True
        ok, _msg = broker.request(_local_service_info())
    assert ok is True                     # approved by the responder
    assert calls, ("tainted turn auto-approved the cached grant instead of "
                   "prompting the human")


# ------------------------------------------------ request payload & port tracking --

def test_local_service_request_carries_ports_and_cli():
    captured = {}

    def responder(req):
        captured["req"] = req
        return True, ""

    broker = security.SessionPermissionBroker(
        "s", interactive=True, responder=responder)
    ok, _msg = broker.request(_local_service_info())
    assert ok is True
    req = captured["req"]
    assert req.category == security.CAT_LOCAL_SERVICE
    assert req.service_ports == (13305,)
    assert req.service_cli == "lemonade"
    d = req.to_dict()
    assert d["service_ports"] == [13305]
    assert d["service_cli"] == "lemonade"
    assert broker.active_local_service_ports() == (13305,)


def test_local_service_ports_deduped_and_sorted(tmp_path):
    broker = security.SessionPermissionBroker("s", interactive=True)
    broker._record_local_service_ports((13305, 80, 13305, True, "x", 70000))
    ctx = session_ctx.SessionContext(session_id="s", root=tmp_path,
                                     permission_broker=broker)
    with session_ctx.use_session(ctx):
        assert broker.active_local_service_ports() == (80, 13305)
        assert security.active_local_service_ports() == (80, 13305)


def test_active_local_service_ports_empty_without_session():
    assert security.active_local_service_ports() == ()


# ------------------------------------------------------------------- detection --

def test_detect_local_service_target_clis_and_ports():
    lemonade = security.detect_local_service_target(
        ["lemonade", "config", "set", "x", "y"])
    assert lemonade == {
        "cli": "lemonade",
        "ports": (13305,),
        "target_summary": "local service CLI `lemonade` (loopback port 13305)",
        "key": "local_service:lemonade:13305",
    }

    curl_local = security.detect_local_service_target(
        "curl http://localhost:13305/api/v1/health")
    assert curl_local["cli"] == ""
    assert curl_local["ports"] == (13305,)
    assert curl_local["key"] == "port:13305"

    curl_127 = security.detect_local_service_target(
        "curl http://127.0.0.1:11434/api/tags")
    assert curl_127["ports"] == (11434,)

    ollama = security.detect_local_service_target(["ollama", "list"])
    assert ollama["cli"] == "ollama"
    assert ollama["ports"] == (11434,)

    docker = security.detect_local_service_target(["docker", "ps"])
    assert docker["cli"] == "docker"
    assert docker["ports"] == ()

    ipv6 = security.detect_local_service_target(["curl", "[::1]:8080"])
    assert ipv6["ports"] == (8080,)


def test_detect_local_service_target_explicit_port_flag():
    lemonade = security.detect_local_service_target(
        ["lemonade", "config", "set", "--port", "13306"])
    assert lemonade["cli"] == "lemonade"
    assert lemonade["ports"] == (13306,)


def test_detect_local_service_target_returns_none_for_project_commands():
    for cmd in (["pytest", "-q"], ["python", "script.py"], ["git", "status"],
                ["python", "-m", "unittest"], ["ruff", "check", "."],
                ["npm", "test"]):
        assert security.detect_local_service_target(cmd) is None, cmd
    # A bare dev server host without a loopback host:port is NOT flagged.
    assert security.detect_local_service_target(
        ["uvicorn", "app:app", "--host", "127.0.0.1", "--port", "8000"]) is None
    # A plain `brew install` is a package installer, not a service command.
    assert security.detect_local_service_target(["brew", "install", "x"]) is None


def test_detect_local_service_target_brew_services():
    svc = security.detect_local_service_target(["brew", "services", "list"])
    assert svc is not None
    assert svc["cli"] == "brew services"
    assert svc["ports"] == ()


def test_detect_local_service_target_shell_wrapper_recursion():
    # A shell running a local-service CLI through `-c` is still a local
    # service (WP-8501): the wrapper must not mask the wrapped command.
    bash = security.detect_local_service_target(
        'bash -c "lemonade config set a b"')
    assert bash["cli"] == "lemonade"
    assert bash["ports"] == (13305,)

    sh = security.detect_local_service_target('sh -c "ollama list"')
    assert sh["cli"] == "ollama"
    assert sh["ports"] == (11434,)

    chained = security.detect_local_service_target(
        'bash -c "echo hi && docker ps"')
    assert chained["cli"] == "docker"
    assert chained["ports"] == ()


def test_detect_local_service_target_env_wrapper():
    # `env NAME=VAL ...` prefixes the real command; the local-service CLI must
    # still be detected after unwrapping (WP-8501).
    env = security.detect_local_service_target("env FOO=1 lemonade status")
    assert env["cli"] == "lemonade"
    assert env["ports"] == (13305,)


def test_detect_local_service_target_shell_echo_still_none():
    # Ordinary shell payloads stay clean `None`.
    assert security.detect_local_service_target('bash -c "echo hi"') is None
    assert security.detect_local_service_target('bash -c "echo hello"') is None
    assert security.detect_local_service_target(["python", "-m", "pytest"]) is None


# ---------------------------------------------------- dynamic external-rw mounts --

def test_select_command_external_rw_paths_mounts_only_referenced(tmp_path):
    nginx = tmp_path / "my_nginx"
    nginx.mkdir()
    other = tmp_path / "other"
    other.mkdir()
    approved = (nginx, other)
    got = security.select_command_external_rw_paths(
        ["nano", str(nginx / "nginx.conf")], approved, cwd=tmp_path)
    assert got == (nginx.resolve(),)
    assert other.resolve() not in got
    # A command that references no approved path mounts nothing.
    assert security.select_command_external_rw_paths(
        ["git", "status"], approved, cwd=tmp_path) == ()


def test_select_command_external_rw_paths_never_returns_denylisted(
        tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    ssh = home / ".ssh"
    # Even when ~/.ssh is passed as an approved root, the denylist drops it.
    assert security.select_command_external_rw_paths(
        ["cat", str(ssh / "config")], (ssh,), cwd=tmp_path) == ()
    if os.name != "nt":
        assert security.select_command_external_rw_paths(
            ["cat", "/etc/sudoers"], (Path("/etc/sudoers"),),
            cwd=tmp_path) == ()


def test_select_command_external_rw_paths_blocks_private_etc_alias(tmp_path):
    # On macOS `/etc` resolves to `/private/etc`; the `/private/etc/...`
    # spelling must be dropped from dynamic bind-mounts on every platform.
    for target in (
        "/private/etc/sudoers",
        "/private/etc/sudoers.d/local",
        "/private/etc/passwd",
        "/private/etc/cron.d/evil",
    ):
        assert security.select_command_external_rw_paths(
            ["cat", target], (Path(target),), cwd=tmp_path) == ()


# ----------------------------------------------------- end-to-end tool_run wiring --

def _mock_run_harness(monkeypatch, tmp_path):
    """Patch the OS sandbox + proc.run for a deterministic `tool_run`."""
    proj = tmp_path / "proj"
    proj.mkdir()
    idx = _index(proj)
    cfg = Config()
    cfg.allow_shell = True
    captured = {}

    def fake_wrap(argv, cfg, root, **kw):
        captured["wrap_kw"] = dict(kw)
        return list(argv), ""

    def fake_proc_run(*a, **k):
        captured["proc_kw"] = dict(k)
        return 0, "ok", "", 0.0

    monkeypatch.setattr(sandbox, "backend_name", lambda: "bwrap")
    monkeypatch.setattr(sandbox, "wrap", fake_wrap)
    monkeypatch.setattr(proc, "run", fake_proc_run)
    return idx, cfg, captured


def test_tool_run_local_service_approved_attaches_ports(tmp_path, monkeypatch):
    idx, cfg, captured = _mock_run_harness(monkeypatch, tmp_path)
    broker = security.SessionPermissionBroker(
        "s", interactive=True, responder=lambda req: (True, ""))
    ctx = session_ctx.SessionContext(session_id="s", root=idx.root,
                                     permission_broker=broker)
    with session_ctx.use_session(ctx):
        out = tools.tool_run(idx, cfg, "lemonade config set api-key sk-x")
    assert "RUN:" in out
    assert captured["wrap_kw"]["allowed_loopback_ports"] == (13305,)
    assert captured["proc_kw"]["sandbox_loopback_ports"] == (13305,)
    # The exact scoped CLI/port reached the broker prompt.
    assert broker.active_local_service_ports() == (13305,)


def test_tool_run_local_service_denied_headless(tmp_path, monkeypatch):
    idx, cfg, captured = _mock_run_harness(monkeypatch, tmp_path)
    broker = security.SessionPermissionBroker("s", interactive=False)
    ctx = session_ctx.SessionContext(session_id="s", root=idx.root,
                                     permission_broker=broker)
    with session_ctx.use_session(ctx):
        out = tools.tool_run(idx, cfg, "curl http://localhost:13305/health")
    assert out == security.LOCAL_SERVICE_DENIED_MESSAGE
    # The command was never wrapped or run.
    assert "wrap_kw" not in captured
    assert "proc_kw" not in captured


def test_tool_run_external_write_mounts_only_referenced_root(tmp_path,
                                                             monkeypatch):
    idx, cfg, captured = _mock_run_harness(monkeypatch, tmp_path)
    nginx = tmp_path / "my_nginx"
    nginx.mkdir()
    (nginx / "nginx.conf").write_text("x\n", encoding="utf-8")
    other = tmp_path / "other"
    other.mkdir()
    cfg.allowed_write_roots = (str(nginx), str(other))
    ctx = session_ctx.SessionContext(session_id="s", root=idx.root)
    with session_ctx.use_session(ctx):
        out = tools.tool_run(idx, cfg, f"nano {nginx / 'nginx.conf'}")
    assert "RUN:" in out
    assert captured["wrap_kw"]["extra_rw_paths"] == (nginx.resolve(),)
    assert other.resolve() not in captured["wrap_kw"]["extra_rw_paths"]
    assert captured["proc_kw"]["sandbox_extra_rw"] == (nginx.resolve(),)


def test_tool_run_ordinary_command_no_dynamic_scope(tmp_path, monkeypatch):
    idx, cfg, captured = _mock_run_harness(monkeypatch, tmp_path)
    ctx = session_ctx.SessionContext(session_id="s", root=idx.root)
    with session_ctx.use_session(ctx):
        out = tools.tool_run(idx, cfg, "git status")
    assert "RUN:" in out
    assert captured["wrap_kw"]["allowed_loopback_ports"] == ()
    assert captured["wrap_kw"]["extra_rw_paths"] == ()


# ------------------------------------------------------ Windows proc.run wiring --

def test_proc_run_forwards_dynamic_grants_to_windows_sandbox(monkeypatch,
                                                             tmp_path):
    seen = {}

    def fake_windows_sandboxed(*a, **k):
        seen["extra_rw_paths"] = k.get("extra_rw_paths")
        seen["allowed_loopback_ports"] = k.get("allowed_loopback_ports")
        return 0, "ok", "", 0.0

    monkeypatch.setattr(proc, "_run_deadline", lambda: None)
    monkeypatch.setattr(proc, "os", types.SimpleNamespace(name="nt"))
    monkeypatch.setattr(proc, "_run_windows_sandboxed", fake_windows_sandboxed)
    proc.run(["echo", "hi"], cwd=tmp_path, windows_sandbox=True,
             sandbox_extra_rw=(Path("/x"),), sandbox_loopback_ports=(13305,))
    assert seen["extra_rw_paths"] == (Path("/x"),)
    assert seen["allowed_loopback_ports"] == (13305,)


def test_windows_sandboxed_merges_extra_rw_into_writable_dirs(monkeypatch,
                                                              tmp_path):
    seen = {}

    def fake_run_nt(*a, **k):
        seen["writable_dirs"] = tuple(k.get("writable_dirs") or ())
        return 0, "", "", 0.0, ""

    monkeypatch.setattr(sandbox_win, "_run_nt", fake_run_nt)
    extra = tmp_path / "extra"
    extra.mkdir()
    proc._run_windows_sandboxed(
        ["echo", "hi"], cwd=tmp_path, timeout=5.0, idle_timeout=0.0,
        max_output=8000, env=None, stdin_text=None, cancel_event=None,
        extra_rw_paths=(extra,), allowed_loopback_ports=(13305,))
    assert extra.resolve() in seen["writable_dirs"]


def test_windows_sandboxed_read_only_omits_extra_rw(monkeypatch, tmp_path):
    seen = {}

    def fake_run_nt(*a, **k):
        seen["writable_dirs"] = tuple(k.get("writable_dirs") or ())
        return 0, "", "", 0.0, ""

    monkeypatch.setattr(sandbox_win, "_run_nt", fake_run_nt)
    extra = tmp_path / "extra"
    extra.mkdir()
    proc._run_windows_sandboxed(
        ["echo", "hi"], cwd=tmp_path, timeout=5.0, idle_timeout=0.0,
        max_output=8000, env=None, stdin_text=None, cancel_event=None,
        sandbox_mode="read-only", extra_rw_paths=(extra,))
    assert extra.resolve() not in seen["writable_dirs"]
