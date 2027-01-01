"""WP-9906A Slice 8C: acceptance + security negative controls.

Hermetic (no network, explicit UTF-8 everywhere, fast) coverage of the Plan
08 acceptance surface:

1. Linux Landlock ``--protect-config`` under a bare env
   (``env -u TMPDIR -u TEMP -u TMP``): TMPDIR/TEMP/TMP are exported to the
   writable instance ``tmp_dir``, ``tempfile`` works, and the protected
   configuration stays immutable for direct AND child writes.  Skipped when
   Landlock is unavailable.
2. ``--protect-config gui`` refuses the native QtWebEngine shell with an
   explicit diagnostic and falls back to the browser (no Qt import/crash
   attempt); explicit ``--browser`` stays allowed.
3. Surrogate credential proxy: an approved loopback request receives the real
   header while the caller only ever holds a ``pdc-surrogate-...`` handle;
   negative controls prove a sandboxed subprocess cannot observe the raw
   secret, unapproved destinations/redirects are refused fail-closed without
   secret injection, unknown handles are refused, handles/records/logs never
   carry the raw secret, ``sanitize_env`` swaps known secrets for handles and
   drops unknown secret-looking vars, and the read-only MCP stdio server
   scrubs its process env at startup.
4. 5s auto-backgrounding: default 5.0s threshold (configurable via env),
   long commands auto-promote to managed background jobs with a live tail,
   cancel stops the pid, short commands keep the legacy result shape, and the
   GUI ``/api/runner/job`` + ``/api/runner/job/cancel`` endpoints behave.
5. Fast sensor auto-detection: fake LOCAL ty/ruff/tsgo/tsc/mypy/pyright
   binaries are detected with activation kinds, zero downloads / no network,
   tsgo preferred over npx, and disabled binaries report unavailable.
6. i18n: the autouse language-reset fixture contract and 7-locale parity of
   the new runner keys (plus every ``gui.runner.*`` key the GUI JS references).
7. Scheduler hardening: a targeted deterministic run of the v0.9.4 commit
   fence test file (the Py 3.14 flake fix) in an isolated subprocess.
"""
from __future__ import annotations

import http.client
import http.server
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from pedacito import diagnostics, isolation, net, runner, secrets_store, surrogate_proxy

REPO_ROOT = Path(__file__).resolve().parents[1]
LOCALES = REPO_ROOT / "pedacito" / "locales"
UI_CODES = ("en", "es", "de", "fr", "ja", "pt-br", "zh")

NEW_RUNNER_KEYS = (
    "gui.runner.backgrounded",
    "gui.runner.bg_title",
    "gui.runner.steer",
    "gui.runner.bg_steer_intro",
    "gui.runner.bg_job",
    "gui.runner.bg_after",
    "gui.runner.bg_tail",
    "gui.runner.bg_steer_ask",
    "gui.runner.bg_steer_toast",
    "gui.runner.cancel_failed",
)


@pytest.fixture(autouse=True)
def _clean_surrogates():
    surrogate_proxy.reset_surrogates()
    yield
    surrogate_proxy.reset_surrogates()


def _no_network(monkeypatch):
    """Fail the test loudly if anything tries to open a socket."""
    def _boom(*args, **kwargs):
        raise AssertionError("network access attempted during a "
                             "zero-download sensor/proxy test")
    monkeypatch.setattr(socket, "create_connection", _boom)
    monkeypatch.setattr(socket, "getaddrinfo", _boom)


def _isolated_local_env(monkeypatch):
    """Sensor resolution sees ONLY the fake bin dir on PATH (deterministic)."""
    monkeypatch.setattr(
        diagnostics.env_resolve, "resolve_environment",
        lambda *a, **k: SimpleNamespace(root=None, bin_dirs=(), python=None))
    monkeypatch.setattr(diagnostics, "_tool_bin_dirs", lambda *a, **k: ())


def _pid_alive(pid: int) -> bool:
    if os.name == "nt":
        # os.kill(pid, 0) on Windows calls TerminateProcess, not a probe;
        # reuse the production OpenProcess/GetExitCodeProcess check.
        from pedacito.workspace import _pid_alive as workspace_pid_alive
        return workspace_pid_alive(int(pid))
    try:
        os.kill(int(pid), 0)
    except OSError:
        return False
    try:
        raw = Path(f"/proc/{int(pid)}/stat").read_text(encoding="utf-8")
        if raw.rsplit(")", 1)[-1].split()[0] == "Z":
            return False
    except OSError:
        pass
    return True


# --------------------------------------------------------------------------- #
# 1) Linux Landlock --protect-config under a bare env (no TMPDIR/TEMP/TMP)
# --------------------------------------------------------------------------- #

_BARE_ENV_PROBE = r'''
import json, os, tempfile
from pathlib import Path
import sys
from pedacito import fileio, instances, isolation

cfgdir, proj = Path(sys.argv[1]), Path(sys.argv[2])
cfg = cfgdir / "config.toml"
# Prime tempfile's cache BEFORE activation: a bare env has no TMPDIR/TEMP/TMP.
try:
    tempfile.gettempdir()
except Exception:
    pass
info = isolation.activate_protect_config(
    [cfgdir], apply_os=True, write_roots=[proj])
ident = instances.get_instance_identity()
out = {
    "info": info,
    "tmp_env": {k: os.environ.get(k) for k in ("TMPDIR", "TEMP", "TMP")},
    "tmp_dir": str(ident.tmp_dir.resolve()),
    "gettempdir": str(Path(tempfile.gettempdir()).resolve()),
}
with tempfile.NamedTemporaryFile(delete=False) as fh:
    fh.write(b"ok")
    out["tempfile_path"] = fh.name
out["tempfile_ok"] = Path(out["tempfile_path"]).is_file()
try:
    fileio.write_bytes(cfg, b"agent\n")
    out["direct_write"] = "FAIL"
except Exception as exc:
    out["direct_write"] = type(exc).__name__
child = r"""
import pathlib, sys, tempfile
p = pathlib.Path(sys.argv[1])
try:
    p.write_text("child-hack")
    print("WROTE")
except Exception as exc:
    print("DENIED", type(exc).__name__)
with tempfile.NamedTemporaryFile() as f:
    print("CHILD_TMP_OK", f.name)
"""
p = __import__("subprocess").run(
    [sys.executable, "-c", child, str(cfg)],
    capture_output=True, text=True, encoding="utf-8", timeout=20)
out["child_rc"] = p.returncode
out["child_out"] = p.stdout.strip()
out["cfg_text"] = cfg.read_text(encoding="utf-8")
isolation.reset_isolation_state(cleanup=False)
print("RESULT=" + json.dumps(out))
'''


def test_bare_env_protect_config_exports_writable_tmp_and_blocks_writes(
        tmp_path):
    if not (sys.platform.startswith("linux")
            and isolation._landlock_abi() >= 1):
        pytest.skip("Linux Landlock required for OS protect-config test")
    home = tmp_path / "home"
    cfgdir = home / ".config" / "pedacito"
    cfgdir.mkdir(parents=True)
    cfg = cfgdir / "config.toml"
    cfg.write_text('model = "builder"\n', encoding="utf-8")
    proj = tmp_path / "proj"
    proj.mkdir()
    # Bare env: explicitly NO TMPDIR/TEMP/TMP (the v0.9.8 crash repro).
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_STATE_HOME": str(home / ".local" / "state"),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "XDG_DATA_HOME": str(home / ".local" / "share"),
        "PYTHONPATH": str(REPO_ROOT),
        "LANG": "C.UTF-8",
    }
    done = subprocess.run(
        [sys.executable, "-c", _BARE_ENV_PROBE, str(cfgdir), str(proj)],
        env=env, cwd=str(REPO_ROOT), capture_output=True, text=True,
        encoding="utf-8", timeout=30)
    assert done.returncode == 0, done.stderr
    line = [ln for ln in done.stdout.splitlines()
            if ln.startswith("RESULT=")][-1]
    out = json.loads(line.split("=", 1)[1])
    # Landlock is actually enforced and TMPDIR/TEMP/TMP point at the
    # allow-listed writable instance tmp dir.
    assert out["info"]["os_enforced"] is True
    assert out["tmp_env"]["TMPDIR"] == out["tmp_dir"]
    assert out["tmp_env"]["TEMP"] == out["tmp_dir"]
    assert out["tmp_env"]["TMP"] == out["tmp_dir"]
    assert out["info"].get("tmp_dir") == out["tmp_dir"]
    assert out["gettempdir"] == out["tmp_dir"]
    assert out["tempfile_ok"] is True
    # Protected config stays 100% immutable to in-process AND child writes.
    assert out["direct_write"] == "ProtectedConfigError"
    assert out["cfg_text"] == 'model = "builder"\n'
    assert "WROTE" not in out["child_out"]
    assert "DENIED" in out["child_out"]
    assert "CHILD_TMP_OK" in out["child_out"]


def test_protect_config_gui_falls_back_to_browser_with_diagnostic(tmp_path):
    from pedacito.gui import desktop
    cfgdir = tmp_path / "config"
    cfgdir.mkdir()
    isolation.configure_protect_config([cfgdir])
    try:
        # The refusal diagnostic exists and names the cause without importing
        # or starting QtWebEngine.
        refusal = desktop.protect_config_native_desktop_refusal()
        assert "protect-config" in refusal
        assert "browser" in refusal.lower()
        assert "SIGTRAP" in refusal or "QtWebEngine" in refusal
        launched = desktop.launch_desktop(object(), "http://127.0.0.1:1234/")
        assert launched["tier"] == 2
        assert launched["native"] is False
        assert launched["blocking"] is False
        assert "protect-config" in str(launched.get("reason") or "")
        # Direct launch() refuses before any Qt import.
        assert desktop.launch(object(), "http://127.0.0.1:1234/") == "failed"
        assert "protect-config" in desktop.last_launch_error()
        # Explicit --browser stays fully supported.
        explicit = desktop.launch_desktop(object(), "http://127.0.0.1:1234/",
                                          browser_only=True)
        assert explicit["tier"] == 2
        assert explicit["reason"] == "explicit --browser"
    finally:
        isolation.reset_protect_config()
    # Without protect-config the refusal diagnostic is empty again.
    assert desktop.protect_config_native_desktop_refusal() == ""


# --------------------------------------------------------------------------- #
# 2) Surrogate credential proxy: positive control + negative controls
# --------------------------------------------------------------------------- #

class _EchoServer:
    """Tiny loopback HTTP server recording the Authorization header."""

    def __init__(self, *, redirect_to: str = ""):
        self.auth_headers: list[str] = []
        self.hits = 0
        self.redirect_to = redirect_to
        owner = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_GET(self):
                owner.hits += 1
                owner.auth_headers.append(
                    str(self.headers.get("Authorization") or ""))
                if redirect_to:
                    self.send_response(302)
                    self.send_header("Location", redirect_to)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                body = json.dumps({"auth": owner.auth_headers[-1]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever,
                                       daemon=True)
        self.thread.start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=2)


def _proxy_get(proxy, url, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", proxy.port, timeout=10)
    try:
        conn.request("GET", url, headers=headers or {})
        resp = conn.getresponse()
        body = resp.read()
        return resp.status, body, dict(resp.getheaders())
    finally:
        conn.close()


def test_surrogate_positive_control_approved_loopback_gets_real_header():
    secret = "sk-wp9906c-acceptance-9f3a7c"
    target = _EchoServer()
    try:
        handle = surrogate_proxy.register_surrogate(
            "provider", secret, [f"127.0.0.1:{target.port}"])
        assert handle.startswith(surrogate_proxy.SURROGATE_PREFIX)
        assert secret not in handle
        # The caller only ever holds the opaque handle; the host-side proxy
        # swaps it for the real credential header on the approved host.
        proxy = surrogate_proxy.start_proxy(
            [f"127.0.0.1:{target.port}"], set_default=False)
        try:
            status, body, _ = _proxy_get(
                proxy, f"http://127.0.0.1:{target.port}/echo",
                headers={"Authorization": f"Bearer {handle}"})
            assert status == 200, body
            payload = json.loads(body.decode("utf-8"))
            assert payload["auth"] == f"Bearer {secret}"
            assert target.hits == 1
            assert target.auth_headers[-1] == f"Bearer {secret}"
            assert secret.encode() not in body.split(b'"auth"')[0]
        finally:
            proxy.stop()
        # The direct host-side resolver returns the real header for the
        # approved host only.
        assert surrogate_proxy.resolve_headers(
            handle, f"http://127.0.0.1:{target.port}/") == {
                "Authorization": f"Bearer {secret}"}
    finally:
        target.close()


def test_surrogate_refuses_unapproved_host_redirect_and_unknown_handle():
    secret = "sk-wp9906c-approved-only-4b2e"
    approved = _EchoServer()
    other = _EchoServer()
    try:
        handle = surrogate_proxy.register_surrogate(
            "provider", secret, [f"127.0.0.1:{approved.port}"])
        # Proxy-level allowlist admits both loopback ports; only the
        # credential's own approval may receive the secret.
        proxy = surrogate_proxy.start_proxy(
            [f"127.0.0.1:{approved.port}", f"127.0.0.1:{other.port}"],
            set_default=False)
        try:
            # Unapproved destination for this credential: refused 403, no hit.
            status, body, _ = _proxy_get(
                proxy, f"http://127.0.0.1:{other.port}/echo",
                headers={"Authorization": f"Bearer {handle}"})
            assert status == 403, body
            assert other.hits == 0 and other.auth_headers == []
            assert secret.encode() not in body
            # Unknown/unapproved host outside the allowlist is refused too.
            status_ext, body_ext, _ = _proxy_get(
                proxy, "http://198.51.100.7/echo",
                headers={"Authorization": f"Bearer {handle}"})
            assert status_ext == 403
            assert secret.encode() not in body_ext
            # Unknown handle: refused fail-closed, both at the resolver and
            # through the proxy.
            with pytest.raises(surrogate_proxy.SurrogateDeniedError):
                surrogate_proxy.resolve_headers(
                    "pdc-surrogate-000000000000000000000000",
                    f"http://127.0.0.1:{approved.port}/")
            status2, body2, _ = _proxy_get(
                proxy, f"http://127.0.0.1:{approved.port}/echo",
                headers={"Authorization": "Bearer pdc-surrogate-ffff"})
            assert status2 == 403
            assert secret.encode() not in body2
        finally:
            proxy.stop()

        # Redirects are returned, never followed with credential injection.
        redirector = _EchoServer(
            redirect_to=f"http://127.0.0.1:{other.port}/steal")
        try:
            redirector_handle = surrogate_proxy.register_surrogate(
                "redirect-provider", "sk-wp9906c-redirect-7788",
                [f"127.0.0.1:{redirector.port}"])
            proxy2 = surrogate_proxy.start_proxy(
                [f"127.0.0.1:{redirector.port}",
                 f"127.0.0.1:{other.port}"], set_default=False)
            try:
                status, body, headers = _proxy_get(
                    proxy2, f"http://127.0.0.1:{redirector.port}/r",
                    headers={"Authorization": f"Bearer {redirector_handle}"})
                assert status == 302
                assert headers.get("Location") == redirector.redirect_to
                assert other.hits == 0
                # Even an explicit follow of the redirect target is denied.
                status3, body3, _ = _proxy_get(
                    proxy2, f"http://127.0.0.1:{other.port}/steal",
                    headers={"Authorization": f"Bearer {redirector_handle}"})
                assert status3 == 403
                assert other.hits == 0
                assert b"sk-wp9906c-redirect" not in body3
            finally:
                proxy2.stop()
        finally:
            redirector.close()

        # net.pinned_request fails closed before touching the destination.
        with pytest.raises(surrogate_proxy.SurrogateDeniedError):
            net.pinned_request(
                "GET", f"http://127.0.0.1:{other.port}/echo",
                allowed_hosts=("127.0.0.1",),
                headers={"Authorization": f"Bearer {handle}"})
        assert other.hits == 0
    finally:
        approved.close()
        other.close()


def test_sandboxed_subprocess_cannot_observe_real_secret(monkeypatch,
                                                         tmp_path):
    secret = "sk-wp9906c-sandbox-61a0e2"
    monkeypatch.setenv("OPENAI_API_KEY", secret)
    monkeypatch.setenv("SERVICE_TOKEN", "tok-wp9906c-sandbox-22bb")
    probe = "import json, os; print(json.dumps(dict(os.environ)))"
    result = runner.run_project_command(
        tmp_path, [sys.executable, "-c", probe], timeout=30)
    assert result["ok"] is True, result.get("stderr")
    seen = json.loads(result["stdout"])
    assert "OPENAI_API_KEY" not in seen
    assert "SERVICE_TOKEN" not in seen
    assert secret not in result["stdout"]
    assert "tok-wp9906c-sandbox" not in result["stdout"]
    # Credentials loading can return a handle without ever exposing the raw key.
    resolved = secrets_store.resolve_api_key(
        api_key=secret, surrogate=True, approved_hosts=["api.openai.com"],
        name="openai")
    assert resolved.startswith(surrogate_proxy.SURROGATE_PREFIX)
    assert resolved != secret
    assert secrets_store.resolve_api_key_surrogate(
        api_key=secret, approved_hosts=["api.openai.com"],
        name="openai2").startswith(surrogate_proxy.SURROGATE_PREFIX)
    env_map = secrets_store.surrogate_env_for_config(SimpleNamespace(
        api_key_env="OPENAI_API_KEY", api_key="", api_key_keyring="",
        base_url="https://api.openai.com/v1"))
    assert "OPENAI_API_KEY" in env_map
    assert env_map["OPENAI_API_KEY"].startswith(surrogate_proxy.SURROGATE_PREFIX)


def test_sanitize_env_swaps_known_secret_and_drops_unknown(monkeypatch):
    secret = "sk-wp9906c-sanitize-5d1f"
    handle = surrogate_proxy.register_surrogate(
        "openai", secret, ["api.openai.com"])
    clean = surrogate_proxy.sanitize_env(
        {"PATH": os.environ.get("PATH", ""), "OPENAI_API_KEY": secret,
         "SERVICE_TOKEN": "tok-wp9906c-drop-99aa", "HOME": "/tmp"},
        mapping={"OPENAI_API_KEY": (secret, ["api.openai.com"])})
    assert clean["OPENAI_API_KEY"].startswith(surrogate_proxy.SURROGATE_PREFIX)
    assert clean["OPENAI_API_KEY"] != handle  # name-scoped deterministic
    assert "SERVICE_TOKEN" not in clean       # unknown secret var dropped
    assert secret not in json.dumps(clean)
    # A child launched with the sanitized env only ever sees the handle.
    child = subprocess.run(
        [sys.executable, "-c",
         "import os; print(os.environ.get('OPENAI_API_KEY',''))"],
        env=clean, capture_output=True, text=True, encoding="utf-8",
        timeout=15)
    assert child.returncode == 0
    assert secret not in child.stdout
    assert child.stdout.strip().startswith(surrogate_proxy.SURROGATE_PREFIX)


def test_handle_records_and_job_logs_never_carry_the_raw_secret(
        monkeypatch, tmp_path):
    secret = "sk-wp9906c-opacity-3c8d"
    handle = surrogate_proxy.register_surrogate(
        "opaque", secret, ["api.example.com"])
    cred = surrogate_proxy.credential_for(handle)
    assert cred is not None
    # The raw secret is excluded from repr/str/public dicts (log safety).
    assert secret not in repr(cred)
    assert secret not in str(cred)
    assert secret not in json.dumps(cred.to_public_dict())
    # An auto-backgrounded job's live tail never contains the raw secret even
    # when the child prints its whole (sanitized) environment.
    monkeypatch.setenv("OPENAI_API_KEY", secret)
    code = ("import json, os, time; "
            "print(json.dumps(dict(os.environ)), flush=True); "
            "time.sleep(30)")
    result = runner.run_project_command(
        tmp_path, [sys.executable, "-c", code], timeout=30,
        auto_background_after=0.25)
    assert result["backgrounded"] is True, result
    job_id = result["job_id"]
    try:
        deadline = time.monotonic() + 5.0
        snap = {}
        while time.monotonic() < deadline:
            snap = runner.poll_background_command(tmp_path, job_id)
            if "HOME" in str(snap.get("log_tail") or ""):
                break
            time.sleep(0.05)
        tail = str(snap.get("log_tail") or "")
        assert "HOME" in tail, snap
        assert secret not in tail
        assert "sk-wp9906c-opacity" not in tail
    finally:
        runner.cancel_background_command(tmp_path, job_id)


def test_mcp_stdio_server_scrubs_process_env_at_startup(monkeypatch,
                                                        tmp_path):
    from pedacito import mcp_server
    secret = "sk-wp9906c-mcp-77e1"
    monkeypatch.setenv("OPENAI_API_KEY", secret)
    monkeypatch.setenv("SERVICE_TOKEN", "tok-wp9906c-mcp-42bd")
    served: list[tuple] = []
    monkeypatch.setattr(
        mcp_server, "serve_stdio",
        lambda root, read_only=True: served.append(
            (Path(root).as_posix(), read_only)) or 0)
    assert mcp_server.main(["--root", tmp_path.as_posix()]) == 0
    assert served == [(tmp_path.as_posix(), True)]
    # The read-only stdio server never keeps ambient raw credentials.
    assert os.environ.get("OPENAI_API_KEY", "") != secret
    assert os.environ.get("SERVICE_TOKEN", "") != "tok-wp9906c-mcp-42bd"
    assert secret not in json.dumps(dict(os.environ))


# --------------------------------------------------------------------------- #
# 3) 5-second auto-backgrounding + GUI endpoints
# --------------------------------------------------------------------------- #

def test_auto_background_threshold_default_and_configurable(monkeypatch):
    monkeypatch.delenv(runner.AUTO_BACKGROUND_ENV, raising=False)
    assert runner.DEFAULT_AUTO_BACKGROUND_SECONDS == 5.0
    assert runner.auto_background_threshold() == 5.0
    monkeypatch.setenv(runner.AUTO_BACKGROUND_ENV, "0.35")
    assert runner.auto_background_threshold() == 0.35
    monkeypatch.setenv(runner.AUTO_BACKGROUND_ENV, "0")
    assert runner.auto_background_threshold() == 0.0
    # Garbage falls back to the 5s default.
    monkeypatch.setenv(runner.AUTO_BACKGROUND_ENV, "not-a-number")
    assert runner.auto_background_threshold() == 5.0


def test_long_command_auto_backgrounds_streams_and_cancels(tmp_path):
    code = "import time; print('bg-started', flush=True); time.sleep(30)"
    started = time.monotonic()
    result = runner.run_project_command(
        tmp_path, [sys.executable, "-c", code], timeout=30,
        auto_background_after=0.25)
    elapsed = time.monotonic() - started
    assert result["backgrounded"] is True, result
    assert result["status"] == "running"
    assert result["stopped"] == "backgrounded"
    assert result["ok"] is True
    assert result["job_id"].startswith("job_")
    pid = int(result["pid"])
    assert pid > 0
    assert elapsed < 5.0          # promoted at ~0.25s, never blocked

    # Live tail shows the child's output while it keeps running.
    deadline = time.monotonic() + 5.0
    snap = {}
    while time.monotonic() < deadline:
        snap = runner.poll_background_command(tmp_path, result["job_id"])
        if "bg-started" in str(snap.get("log_tail") or ""):
            break
        time.sleep(0.05)
    assert "bg-started" in snap.get("log_tail", ""), snap
    assert snap.get("status") == "running"
    assert pid == snap.get("pid")

    # Cancel stops the pid; the job settles to stopped/exited.
    cancelled = runner.cancel_background_command(tmp_path, result["job_id"])
    assert cancelled["job_id"] == result["job_id"]
    assert cancelled["status"] in ("stopped", "stop_incomplete")
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline and _pid_alive(pid):
        time.sleep(0.05)
    assert not _pid_alive(pid)
    after = runner.poll_background_command(tmp_path, result["job_id"])
    assert after["status"] in ("stopped", "exited")


def test_short_command_retains_legacy_result_shape(tmp_path):
    short = runner.run_project_command(
        tmp_path, [sys.executable, "-c", "print('short-done')"],
        timeout=10, auto_background_after=1.0)
    assert short["backgrounded"] is False
    assert short["ok"] is True
    assert short["exit_code"] == 0
    assert "short-done" in short["stdout"]
    assert "job_id" not in short


def test_gui_runner_job_endpoints_snapshot_and_cancel(tmp_path):
    from pedacito.gui import server as gui_server
    previous_root = gui_server.STATE.root
    gui_server.STATE.root = tmp_path
    try:
        # Route registration (the GUI polls/cancels through these).
        assert "/api/runner/job" in gui_server.GET_ROUTES
        assert "/api/runner/job/cancel" in gui_server.POST_ROUTES
        code = "import time; time.sleep(30)"
        result = runner.run_project_command(
            tmp_path, [sys.executable, "-c", code], timeout=30,
            auto_background_after=0.25)
        assert result["backgrounded"] is True, result
        job_id = result["job_id"]
        # Snapshot endpoint: 200 with the live job info.
        status, payload = gui_server._runner_job_snapshot({"id": [job_id]})
        assert status == 200, payload
        assert payload["ok"] is True and payload["backgrounded"] is True
        assert payload["job_id"] == job_id
        assert payload["status"] == "running"
        assert int(payload["pid"]) == int(result["pid"])
        # Missing id -> 400; unknown job -> 404.
        assert gui_server._runner_job_snapshot({})[0] == 400
        assert gui_server._runner_job_snapshot({"id": ["job_nope"]})[0] == 404
        # Cancel endpoint: id required, unknown job 404, then 200 stopped.
        assert gui_server._runner_job_cancel(None, {})[0] == 400
        assert gui_server._runner_job_cancel(
            None, {"id": "job_nope"})[0] == 404
        status, payload = gui_server._runner_job_cancel(None, {"id": job_id})
        assert status == 200, payload
        assert payload["stopped"] is True
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and _pid_alive(int(result["pid"])):
            time.sleep(0.05)
        assert not _pid_alive(int(result["pid"]))
    finally:
        gui_server.STATE.root = previous_root


def test_gui_runner_job_endpoints_fail_closed_without_project(monkeypatch):
    from pedacito.gui import server as gui_server
    monkeypatch.setattr(gui_server.STATE, "root", None)
    status, payload = gui_server._runner_job_snapshot({"id": ["job_x"]})
    assert status == 400 and payload["ok"] is False
    status, payload = gui_server._runner_job_cancel(None, {"id": "job_x"})
    assert status == 400 and payload["ok"] is False


# --------------------------------------------------------------------------- #
# 4) Fast local sensor auto-detection (zero downloads, no network)
# --------------------------------------------------------------------------- #

_SENSOR_NAMES = ("ty", "ruff", "tsgo", "tsc", "mypy", "pyright")


def _fake_bin_dir(tmp_path: Path, names=_SENSOR_NAMES) -> Path:
    bin_dir = tmp_path / "fakebin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    for name in names:
        # Windows shutil.which resolves executables via PATHEXT (.EXE etc.),
        # so create a .exe shim there; POSIX uses the extensionless name.
        filename = f"{name}.exe" if os.name == "nt" else name
        exe = bin_dir / filename
        exe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        if os.name != "nt":
            exe.chmod(0o755)
    return bin_dir


def test_fast_local_sensors_detected_with_zero_downloads(tmp_path,
                                                         monkeypatch):
    _no_network(monkeypatch)
    bin_dir = _fake_bin_dir(tmp_path)
    # Isolate resolution from the real machine: only the fake bin dir is on
    # PATH and no venv/sibling bin dirs are consulted.
    monkeypatch.setenv("PATH", str(bin_dir))
    _isolated_local_env(monkeypatch)
    executed: list[list[str]] = []
    monkeypatch.setattr(
        diagnostics.proc, "run",
        lambda argv, **kw: executed.append(list(argv)) or (0, "", "", 0.0))

    project = tmp_path / "project"
    project.mkdir()
    (project / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    sensors = diagnostics.detected_sensors(project)
    by = {s["name"]: s for s in sensors}
    assert set(_SENSOR_NAMES) <= set(by)
    for name in _SENSOR_NAMES:
        entry = by[name]
        assert entry["available"] is True, entry
        assert entry["source"] == "local"
        assert Path(entry["path"]).stem == name
        assert entry["downloads"] == 0 and entry["network_calls"] == 0
    assert by["ty"]["kind"] == "type_checker"
    assert by["ty"]["activation"] == "zero-config"
    assert by["ruff"]["kind"] == "linter"
    assert by["mypy"]["activation"] == "configured-only"
    assert by["pyright"]["activation"] == "configured-only"
    assert by["tsgo"]["activation"] == "zero-config"
    # Detection resolves binaries; it never executes anything and never
    # touches the network (blocked above).
    assert executed == []

    # detect() wires the zero-config local sensors (ty needs no config).
    checks = diagnostics.detect(project, ["a.py"])
    labels = {c.label for c in checks}
    assert "ruff" in labels and "ty" in labels
    # configured-only checkers stay absent without project config.
    assert "mypy" not in labels and "pyright" not in labels
    assert executed == []

    # Disabled binaries report unavailable (nothing is ever downloaded).
    for candidate in list(bin_dir.iterdir()):
        if candidate.stem == "ty":
            candidate.unlink()
    sensors2 = diagnostics.detected_sensors(project)
    by2 = {s["name"]: s for s in sensors2}
    assert by2["ty"]["available"] is False and by2["ty"]["path"] == ""
    assert by2["ruff"]["available"] is True


def test_detect_prefers_local_tsgo_over_npx(tmp_path, monkeypatch):
    _no_network(monkeypatch)
    bin_dir = _fake_bin_dir(tmp_path, names=("tsgo", "npx"))
    monkeypatch.setenv("PATH", str(bin_dir))
    _isolated_local_env(monkeypatch)
    project = tmp_path / "js"
    project.mkdir()
    (project / "package.json").write_text('{"name": "x"}', encoding="utf-8")
    (project / "tsconfig.json").write_text("{}", encoding="utf-8")
    checks = diagnostics.detect(project, [])
    # tsgo runs from its own local binary -- never via npx, never a download.
    assert [(c.label, c.argv) for c in checks] == \
        [("tsgo", ["tsgo", "--noEmit"])]
    assert not any("npx" in str(a) for c in checks for a in c.argv)


# --------------------------------------------------------------------------- #
# 5) i18n: autouse reset fixture contract + 7-locale parity
# --------------------------------------------------------------------------- #

def _conftest_module():
    """Load ``tests/conftest.py`` even though ``tests`` is not a package."""
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "_wp9906c_conftest", Path(__file__).with_name("conftest.py"))
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_i18n_autouse_fixture_resets_leaks_and_restores_previous():
    from pedacito import i18n
    fixture = _conftest_module()._isolate_i18n_language
    raw = getattr(fixture, "__wrapped__", None)
    assert raw is not None, "pytest fixture lost its __wrapped__"
    i18n.set_current_lang("es")          # a leak from a previous test
    i18n.load_catalog("en")              # real catalog cached BEFORE setup
    gen = raw()
    next(gen)                            # setup resets to the default
    assert i18n.get_current_lang() == i18n.DEFAULT_LANGUAGE
    i18n.set_current_lang("ja")          # the test body switches language
    # A stub key that exists in NO shipped catalog, so its disappearance
    # after teardown can only mean the snapshot was restored.
    i18n._catalogs["en"] = {"wp9906c.stub.key": "STUBBED"}
    assert i18n.t("wp9906c.stub.key") == "STUBBED"
    gen.close()                         # teardown restores both
    assert i18n.get_current_lang() == "es"
    assert "wp9906c.stub.key" not in i18n._catalogs["en"]
    assert i18n._catalogs["en"], "the real en catalog is still cached"
    i18n.set_current_lang(i18n.DEFAULT_LANGUAGE)   # leave the process clean


def test_seven_locales_carry_the_new_runner_keys_with_parity():
    catalogs = {}
    for code in UI_CODES:
        pairs = json.loads((LOCALES / f"{code}.json").read_bytes()
                           .decode("utf-8"), object_pairs_hook=list)
        keys = [key for key, _ in pairs]
        assert len(keys) == len(set(keys)), f"{code}: duplicate locale keys"
        data = dict(pairs)
        assert isinstance(data, dict), code
        catalogs[code] = data
    en = catalogs["en"]
    for code, catalog in catalogs.items():
        assert set(catalog) == set(en), {
            "missing": sorted(set(en) - set(catalog)),
            "extra": sorted(set(catalog) - set(en))}
        for key in NEW_RUNNER_KEYS:
            value = catalog.get(key, "")
            assert isinstance(value, str) and value.strip(), (code, key)
    # Every gui.runner.* key the GUI JS references exists in the catalog
    # (guards future key drift between runner_drawer.js and the locales).
    js = (REPO_ROOT / "pedacito" / "gui" / "static" / "views"
          / "runner_drawer.js").read_text(encoding="utf-8")
    referenced = set(re.findall(r"PDC\.t\('(gui\.runner\.[a-z_]+)'", js))
    assert referenced, "no gui.runner keys found in runner_drawer.js"
    missing = sorted(k for k in referenced if k not in en)
    assert not missing, missing