"""WP-9906A Slice 8A: Landlock TMPDIR/GUI fallback, Surrogate Proxy, 5s async.

Positive and negative controls for the OS-enforced protect-config temp-dir
export, QtWebEngine/browser fallback diagnostic, opaque surrogate credential
handling (approved loopback injection, unapproved destination/redirect
refusal, secret-free child env), and short-threshold auto-background + cancel.
"""
from __future__ import annotations

import http.client
import http.server
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from pedacito import isolation, net, runner, secrets_store, surrogate_proxy

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _clean_surrogates():
    surrogate_proxy.reset_surrogates()
    yield
    surrogate_proxy.reset_surrogates()


# --------------------------------------------------------------------------- #
# 1) Linux --protect-config Landlock TMPDIR/TEMP/TMP + GUI fallback
# --------------------------------------------------------------------------- #

_PROBE_TMP = r'''
import json, os, tempfile
from pathlib import Path
import sys
from pedacito import fileio, instances, isolation

cfgdir, proj = Path(sys.argv[1]), Path(sys.argv[2])
cfg = cfgdir / "config.toml"
# Prime tempfile's cache before activation (bare env has no TMPDIR/TEMP/TMP).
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
import os, pathlib, sys, tempfile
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
    capture_output=True, text=True, timeout=20)
out["child_rc"] = p.returncode
out["child_out"] = p.stdout.strip()
out["cfg_text"] = cfg.read_text(encoding="utf-8")
isolation.reset_isolation_state(cleanup=False)
print("RESULT=" + json.dumps(out))
'''


def test_protect_config_exports_landlock_writable_tmp_under_bare_env(tmp_path):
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
    # Bare env: explicitly no TMPDIR/TEMP/TMP.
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
        [sys.executable, "-c", _PROBE_TMP, str(cfgdir), str(proj)],
        env=env, cwd=str(REPO_ROOT), capture_output=True, text=True,
        encoding="utf-8", timeout=30)
    assert done.returncode == 0, done.stderr
    line = [ln for ln in done.stdout.splitlines()
            if ln.startswith("RESULT=")][-1]
    out = json.loads(line.split("=", 1)[1])
    assert out["info"]["os_enforced"] is True
    assert out["tmp_env"]["TMPDIR"] == out["tmp_dir"]
    assert out["tmp_env"]["TEMP"] == out["tmp_dir"]
    assert out["tmp_env"]["TMP"] == out["tmp_dir"]
    assert out["info"].get("tmp_dir") == out["tmp_dir"]
    assert out["gettempdir"] == out["tmp_dir"]
    assert out["tempfile_ok"] is True
    # Protected configuration remains 100% immutable to in-process and child.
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
        launched = desktop.launch_desktop(object(), "http://127.0.0.1:1234/")
        assert launched["tier"] == 2
        assert launched["native"] is False
        assert launched["blocking"] is False
        reason = str(launched.get("reason") or "")
        assert "protect-config" in reason
        assert "browser" in reason.lower()
        assert "SIGTRAP" in reason or "QtWebEngine" in reason
        # Direct launch() also refuses before importing/starting Qt.
        assert desktop.launch(object(), "http://127.0.0.1:1234/") == "failed"
        assert "protect-config" in desktop.last_launch_error()
        # Explicit --browser stays supported.
        explicit = desktop.launch_desktop(object(), "http://127.0.0.1:1234/",
                                          browser_only=True)
        assert explicit["tier"] == 2 and explicit["reason"] == "explicit --browser"
    finally:
        isolation.reset_protect_config()


# --------------------------------------------------------------------------- #
# 2) Surrogate credential proxy: approved injection, fail-closed refusal
# --------------------------------------------------------------------------- #

class _EchoServer:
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


def test_surrogate_proxy_injects_real_header_only_on_approved_host():
    secret = "sk-wp9906-real-secret-9f3a7c"
    target = _EchoServer()
    try:
        handle = surrogate_proxy.register_surrogate(
            "provider", secret, [f"127.0.0.1:{target.port}"])
        assert handle.startswith("pdc-surrogate-")
        assert secret not in handle
        # Approved loopback request through the host-side proxy gets the real
        # credential header, while the caller only ever held the handle.
        proxy = surrogate_proxy.start_proxy(
            [f"127.0.0.1:{target.port}"], set_default=False)
        try:
            status, body, _ = _proxy_get(
                proxy, f"http://127.0.0.1:{target.port}/echo",
                headers={"Authorization": f"Bearer {handle}"})
            assert status == 200, body
            payload = json.loads(body.decode())
            assert payload["auth"] == f"Bearer {secret}"
            assert target.hits == 1
            assert target.auth_headers[-1] == f"Bearer {secret}"
        finally:
            proxy.stop()
        # Direct resolver also returns the real header for an approved host.
        assert surrogate_proxy.resolve_headers(
            handle, f"http://127.0.0.1:{target.port}/") == {
                "Authorization": f"Bearer {secret}"}
    finally:
        target.close()


def test_surrogate_proxy_refuses_unapproved_host_and_redirect():
    secret = "sk-wp9906-approved-only-4b2e"
    approved = _EchoServer()
    other = _EchoServer()
    try:
        handle = surrogate_proxy.register_surrogate(
            "provider", secret, [f"127.0.0.1:{approved.port}"])
        # Proxy-level allowlist admits both loopback ports; only the
        # credential's own approval is allowed to receive the secret.
        proxy = surrogate_proxy.start_proxy(
            [f"127.0.0.1:{approved.port}", f"127.0.0.1:{other.port}"],
            set_default=False)
        try:
            status, body, _ = _proxy_get(
                proxy, f"http://127.0.0.1:{other.port}/echo",
                headers={"Authorization": f"Bearer {handle}"})
            assert status == 403, body
            assert other.hits == 0
            assert other.auth_headers == []
            assert secret.encode() not in body
            # Unknown/unapproved host outside the allowlist is refused too.
            status2, body2, _ = _proxy_get(
                proxy, "http://198.51.100.7/echo",
                headers={"Authorization": f"Bearer {handle}"})
            assert status2 == 403
            assert secret.encode() not in body2
        finally:
            proxy.stop()

        # Redirects are returned, never followed with credential injection.
        redirector = _EchoServer(
            redirect_to=f"http://127.0.0.1:{other.port}/steal")
        try:
            redirector_handle = surrogate_proxy.register_surrogate(
                "redirect-provider", "sk-redirect-secret-7788",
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
                # Redirect target request (if a client follows) is denied.
                status3, body3, _ = _proxy_get(
                    proxy2, f"http://127.0.0.1:{other.port}/steal",
                    headers={"Authorization": f"Bearer {redirector_handle}"})
                assert status3 == 403
                assert other.hits == 0
                assert b"sk-redirect-secret" not in body3
            finally:
                proxy2.stop()
        finally:
            redirector.close()

        # net.pinned_request fails closed before hitting the destination.
        with pytest.raises(surrogate_proxy.SurrogateDeniedError):
            net.pinned_request(
                "GET", f"http://127.0.0.1:{other.port}/echo",
                allowed_hosts=("127.0.0.1",),
                headers={"Authorization": f"Bearer {handle}"})
        assert other.hits == 0
    finally:
        approved.close()
        other.close()


def test_sandboxed_subprocess_cannot_observe_real_secret(monkeypatch, tmp_path):
    secret = "sk-wp9906-sandbox-secret-61a0e2"
    monkeypatch.setenv("OPENAI_API_KEY", secret)
    monkeypatch.setenv("SERVICE_TOKEN", "tok-sandbox-secret-22bb")
    # Child process launched through the runner sees neither raw secret.
    probe = ("import json, os; print(json.dumps(dict(os.environ)))")
    result = runner.run_project_command(
        tmp_path, [sys.executable, "-c", probe], timeout=30)
    assert result["ok"] is True, result["stderr"]
    seen = json.loads(result["stdout"])
    assert "OPENAI_API_KEY" not in seen
    assert "SERVICE_TOKEN" not in seen
    assert secret not in result["stdout"]
    assert "tok-sandbox-secret-22bb" not in result["stdout"]

    # Explicit sanitize_env replaces a mapped credential with an opaque handle
    # and drops unknown secret-looking vars; a child never sees the real value.
    handle = surrogate_proxy.register_surrogate(
        "openai", secret, ["api.openai.com"])
    clean = surrogate_proxy.sanitize_env(
        {"PATH": os.environ.get("PATH", ""), "OPENAI_API_KEY": secret,
         "SERVICE_TOKEN": "tok-sandbox-secret-22bb", "HOME": "/tmp"},
        mapping={"OPENAI_API_KEY": (secret, ["api.openai.com"])},
    )
    assert clean["OPENAI_API_KEY"].startswith("pdc-surrogate-")
    assert clean["OPENAI_API_KEY"] != handle  # name-scoped deterministic handle
    assert "SERVICE_TOKEN" not in clean
    assert secret not in json.dumps(clean)
    child = subprocess.run(
        [sys.executable, "-c",
         "import os; print(os.environ.get('OPENAI_API_KEY',''))"],
        env=clean, capture_output=True, text=True, encoding="utf-8",
        timeout=15)
    assert child.returncode == 0
    assert secret not in child.stdout
    assert child.stdout.strip().startswith("pdc-surrogate-")

    # Credentials loading can return a handle without ever exposing the raw key.
    resolved = secrets_store.resolve_api_key(
        api_key=secret, surrogate=True, approved_hosts=["api.openai.com"],
        name="openai")
    assert resolved.startswith("pdc-surrogate-")
    assert resolved != secret
    assert secrets_store.resolve_api_key_surrogate(
        api_key=secret, approved_hosts=["api.openai.com"],
        name="openai2").startswith("pdc-surrogate-")
    env_map = secrets_store.surrogate_env_for_config(SimpleNamespace(
        api_key_env="OPENAI_API_KEY", api_key="", api_key_keyring="",
        base_url="https://api.openai.com/v1"))
    assert "OPENAI_API_KEY" in env_map
    assert env_map["OPENAI_API_KEY"].startswith("pdc-surrogate-")


# --------------------------------------------------------------------------- #
# 3) 5-second (configurable) async foreground command backgrounding
# --------------------------------------------------------------------------- #

def _pid_alive(pid: int) -> bool:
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


def test_auto_background_threshold_default_and_configurable(monkeypatch):
    monkeypatch.delenv(runner.AUTO_BACKGROUND_ENV, raising=False)
    assert runner.DEFAULT_AUTO_BACKGROUND_SECONDS == 5.0
    assert runner.auto_background_threshold() == 5.0
    monkeypatch.setenv(runner.AUTO_BACKGROUND_ENV, "0.35")
    assert runner.auto_background_threshold() == 0.35
    monkeypatch.setenv(runner.AUTO_BACKGROUND_ENV, "0")
    assert runner.auto_background_threshold() == 0.0


def test_long_foreground_command_auto_backgrounds_streams_and_cancels(tmp_path):
    code = ("import time; print('bg-started', flush=True); "
            "time.sleep(30)")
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
    assert elapsed < 5.0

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

    cancelled = runner.cancel_background_command(tmp_path, result["job_id"])
    assert cancelled["job_id"] == result["job_id"]
    assert cancelled["status"] in ("stopped", "stop_incomplete")
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline and _pid_alive(pid):
        time.sleep(0.05)
    assert not _pid_alive(pid)
    after = runner.poll_background_command(tmp_path, result["job_id"])
    assert after["status"] in ("stopped", "exited")

    # Short commands retain the legacy synchronous result shape.
    short = runner.run_project_command(
        tmp_path, [sys.executable, "-c", "print('short-done')"],
        timeout=10, auto_background_after=1.0)
    assert short["backgrounded"] is False
    assert short["ok"] is True
    assert short["exit_code"] == 0
    assert "short-done" in short["stdout"]
    assert "job_id" not in short
