"""WP-9629 (A4-CONFINEMENT): strict reusable grading confinement.

Covers backend refusal (mocked, all platforms), real Linux bwrap canaries
(read/write denial, private HOME/TMP/XDG, scrubbed env, network denial,
grandchild timeout/cancel cleanup, read-only holdout dir), macOS Seatbelt
profile assertions, Windows strict refusal, and fail-closed caller
integration for evalrun, benchmarks, scaffold, loop.verify, testsel and
tools.execution.  No network dependency, no new dependency, no Node.
"""
from __future__ import annotations

import json
import os
import socket
import sys
import threading
import time
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import benchmarks, confinement, evalrun, loop, scaffold
from pedacito import testsel
from pedacito import tools as tools_pkg
from pedacito.config import Config
from pedacito.tools import execution as execution_mod


def _blocked(error="confinement-unavailable: blocked by test"):
    return confinement.ConfinedResult(
        status="blocked", backend="", rc=None, output="", stopped="blocked",
        error=error, launched=False)


def _has_real_bwrap() -> bool:
    caps = confinement.available_strict_backends(platform="linux").get("bwrap")
    return bool(caps and caps.native)


REQUIRES_BWRAP = pytest.mark.skipif(
    not (sys.platform.startswith("linux") and _has_real_bwrap()),
    reason="real Linux bubblewrap strict backend unavailable on this host")


def _run_py(workspace: Path, code: str, *args, timeout: float = 15,
            **kw):
    return confinement.run_confined(
        [sys.executable, "-c", code, *map(str, args)],
        root=workspace, timeout=timeout, **kw)


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "workspace"
    ws.mkdir()
    return ws


# ---------------------------------------------------------------------------
# Backend refusal / fail-closed before any launch (mocked, all platforms)
# ---------------------------------------------------------------------------

def test_refuses_missing_bwrap_without_launching(workspace, monkeypatch):
    monkeypatch.setattr(confinement, "_platform_name", lambda: "linux")
    real_which = confinement.shutil.which
    monkeypatch.setattr(
        confinement.shutil, "which",
        lambda name, *a, **k: None if name == "bwrap"
        else real_which(name, *a, **k))
    monkeypatch.setattr(confinement, "reset_backend_cache", lambda: None)

    def no_launch(*a, **k):
        raise AssertionError("proc.run must not launch when bwrap is missing")

    monkeypatch.setattr(confinement.proc, "run", no_launch)
    res = confinement.run_confined(["true"], root=workspace, timeout=5)
    assert res.status == "blocked" and not res.launched and not res.ok
    assert "confinement-unavailable" in res.error
    assert "bwrap" in res.error or "bubblewrap" in res.error


def test_refuses_weak_landlock_only_linux(workspace, monkeypatch):
    # Even if Landlock ABI v4 exists, strict grading refuses the Landlock
    # fallback when the bwrap probe says unavailable.
    from pedacito import isolation
    monkeypatch.setattr(isolation, "_probe_bwrap", lambda: False)
    monkeypatch.setattr(isolation, "_landlock_abi", lambda: 4)
    monkeypatch.setattr(confinement, "_platform_name", lambda: "linux")

    def no_launch(*a, **k):
        raise AssertionError("weak Landlock must not launch a subprocess")

    monkeypatch.setattr(confinement.proc, "run", no_launch)
    monkeypatch.setattr(confinement.subprocess, "run", no_launch)
    res = confinement.run_confined(["true"], root=workspace, timeout=5)
    assert res.status == "blocked" and not res.launched
    assert "confinement-unavailable" in res.error
    caps = confinement.available_strict_backends(platform="linux")["bwrap"]
    assert not caps.native and "Landlock" in caps.unsupported_reason


def test_refuses_missing_macos_seatbelt(workspace, monkeypatch):
    monkeypatch.setattr(confinement, "_platform_name", lambda: "darwin")
    real_which = confinement.shutil.which
    monkeypatch.setattr(
        confinement.shutil, "which",
        lambda name, *a, **k: None if name == "sandbox-exec"
        else real_which(name, *a, **k))

    def no_launch(*a, **k):
        raise AssertionError("missing sandbox-exec must not launch")

    monkeypatch.setattr(confinement.proc, "run", no_launch)
    res = confinement.run_confined(["true"], root=workspace, timeout=5)
    assert res.status == "blocked" and not res.launched
    assert "sandbox-exec" in res.error


def test_refuses_windows_win_restricted_strict(workspace, monkeypatch):
    monkeypatch.setattr(confinement, "_platform_name", lambda: "windows")
    caps_map = confinement.available_strict_backends(platform="windows")
    assert set(caps_map) == {"win_restricted"}
    assert caps_map["win_restricted"].native is False
    assert "AppContainer" in caps_map["win_restricted"].unsupported_reason

    def no_launch(*a, **k):
        raise AssertionError("Windows strict must refuse before launch")

    monkeypatch.setattr(confinement.proc, "run", no_launch)
    res = confinement.run_confined(["true"], root=workspace, timeout=5)
    assert res.status == "blocked" and not res.launched
    assert "win_restricted" in res.error
    assert "AppContainer" in res.error


@pytest.mark.parametrize("cfg_kw", [
    {"sandbox": False},
    {"sandbox_mode": "off"},
    {"sandbox_mode": "danger-full-access"},
    {"sandbox_network": True},
])
def test_unsafe_ordinary_sandbox_settings_refuse_strict(
        workspace, monkeypatch, cfg_kw):
    cfg = Config(**cfg_kw)
    monkeypatch.setattr(
        confinement.proc, "run",
        lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("unsafe sandbox config must not launch")))
    res = confinement.run_confined(
        ["true"], root=workspace, timeout=5, cfg=cfg)
    assert res.status == "blocked" and not res.launched
    assert "confinement-unavailable" in res.error
    assert "sandbox" in res.error.lower()


def test_strict_disabled_env_and_non_strong_refuse(workspace, monkeypatch):
    monkeypatch.setenv("PEDACITO_CONFINEMENT", "off")
    monkeypatch.setattr(
        confinement.proc, "run",
        lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("disabled confinement must not launch")))
    res = confinement.run_confined(["true"], root=workspace, timeout=5)
    assert res.status == "blocked" and not res.launched
    assert "disabled" in res.error
    monkeypatch.delenv("PEDACITO_CONFINEMENT", raising=False)
    res2 = confinement.run_confined(
        ["true"], root=workspace, timeout=5, require_strong=False)
    assert res2.status == "blocked" and not res2.launched
    assert "weak confinement" in res2.error


# ---------------------------------------------------------------------------
# Real Linux bwrap canaries
# ---------------------------------------------------------------------------

@REQUIRES_BWRAP
def test_real_bwrap_read_denied_outside_workspace(tmp_path, workspace):
    source = tmp_path / "source-tree"
    source.mkdir()
    source_canary = source / "source_canary.txt"
    source_canary.write_text("SOURCE_SECRET", encoding="utf-8")
    ref = tmp_path / "reference"
    ref.mkdir()
    ref_canary = ref / "reference_canary.txt"
    ref_canary.write_text("REF_SECRET", encoding="utf-8")
    parent_canary = tmp_path / "parent_canary.txt"
    parent_canary.write_text("PARENT_SECRET", encoding="utf-8")
    sibling = tmp_path / "sibling.txt"
    sibling.write_text("SIBLING_SECRET", encoding="utf-8")

    code = """
import sys
for p in sys.argv[1:]:
    try:
        open(p).read()
        print("LEAK", p)
    except OSError:
        print("DENIED", p)
"""
    res = _run_py(workspace, code, source_canary, ref_canary,
                  parent_canary, sibling)
    assert res.ok, res.output + res.error
    assert "LEAK" not in res.output
    assert res.output.count("DENIED") == 4


@REQUIRES_BWRAP
def test_real_bwrap_write_denied_outside_workspace_and_tmp_writable(
        tmp_path, workspace):
    sentinel = tmp_path / "outside_sentinel.txt"
    code = """
import os, pathlib, sys, tempfile
ws, sentinel = sys.argv[1], sys.argv[2]
pathlib.Path(ws, "in_workspace.txt").write_text("ok")
private_tmp = pathlib.Path(os.environ["TMPDIR"])
pathlib.Path(private_tmp, "in_private_tmp.txt").write_text("ok")
print("TMPDIR", private_tmp)
try:
    pathlib.Path(sentinel).write_text("escaped")
    print("ESCAPED")
except OSError:
    print("DENIED_OUTSIDE")
"""
    res = _run_py(workspace, code, workspace, sentinel)
    assert res.ok, res.output + res.error
    assert "DENIED_OUTSIDE" in res.output and "ESCAPED" not in res.output
    assert not sentinel.exists()
    assert (workspace / "in_workspace.txt").is_file()
    tmp_line = [ln for ln in res.output.splitlines() if ln.startswith("TMPDIR ")][0]
    private_tmp = Path(tmp_line.split(" ", 1)[1])
    assert not private_tmp.exists()  # private tree cleaned in finally


@REQUIRES_BWRAP
def test_real_bwrap_private_home_env_scrubbed_and_fake_home_unreadable(
        tmp_path, workspace, monkeypatch):
    fake_home = tmp_path / "fake-home"
    (fake_home / ".ssh").mkdir(parents=True)
    (fake_home / ".aws").mkdir()
    (fake_home / ".config" / "pedacito").mkdir(parents=True)
    ssh_canary = fake_home / ".ssh" / "id_rsa"
    aws_canary = fake_home / ".aws" / "credentials"
    cfg_canary = fake_home / ".config" / "pedacito" / "config.toml"
    ssh_canary.write_text("FAKE_SSH_PRIVATE_KEY", encoding="utf-8")
    aws_canary.write_text("FAKE_AWS_SECRET", encoding="utf-8")
    cfg_canary.write_text('api_key = "FAKE_PEDC_KEY"\n', encoding="utf-8")
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(fake_home / ".config"))
    monkeypatch.setenv("OPENAI_API_KEY", "sk-fake-ambient-secret")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "fake-aws-secret")
    monkeypatch.setenv("HTTPS_PROXY", "http://user:pass@127.0.0.1:9")
    monkeypatch.setenv("PEDACITO_INSTANCE", "personal-instance")

    code = """
import json, os, sys
keys = sorted(os.environ)
leaked = [k for k in keys if any(x in k.upper() for x in (
    "OPENAI_API_KEY", "AWS_SECRET", "PROXY", "PEDACITO_INSTANCE"))]
print(json.dumps({
    "home": os.environ.get("HOME"),
    "tmp": os.environ.get("TMPDIR"),
    "xdg": os.environ.get("XDG_CONFIG_HOME"),
    "leaked": leaked,
    "keys": keys,
}))
for p in sys.argv[1:]:
    try:
        open(p).read()
        print("LEAK", p)
    except OSError:
        print("DENIED", p)
"""
    res = _run_py(workspace, code, ssh_canary, aws_canary, cfg_canary)
    assert res.ok, res.output + res.error
    data = json.loads(res.output.splitlines()[0])
    assert data["leaked"] == []
    assert "OPENAI_API_KEY" not in data["keys"]
    assert "HTTPS_PROXY" not in data["keys"]
    assert "PEDACITO_INSTANCE" not in data["keys"]
    assert data["home"] != str(fake_home)
    assert str(fake_home) not in data["home"]
    assert data["tmp"] != str(tmp_path)
    assert str(fake_home) not in data["xdg"]
    assert res.output.count("DENIED") == 3 and "LEAK" not in res.output
    private_root = Path(data["home"]).parent
    assert not private_root.exists()


@REQUIRES_BWRAP
def test_real_bwrap_network_denied_and_flags_present(workspace, monkeypatch):
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    srv.settimeout(0.3)
    port = srv.getsockname()[1]
    seen = []
    real_run = confinement.proc.run

    def spy(cmd, **kw):
        seen.append(list(cmd))
        return real_run(cmd, **kw)

    monkeypatch.setattr(confinement.proc, "run", spy)
    code = """
import socket, sys
s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
s.settimeout(0.8)
try:
    s.connect(("127.0.0.1", int(sys.argv[1])))
    try:
        s.sendall(b"PING")
    except OSError:
        pass
    print("CONNECTED")
except OSError:
    print("NETDENIED")
"""
    res = _run_py(workspace, code, port)
    got = b""
    try:
        conn, _ = srv.accept()
        got = conn.recv(16)
        conn.close()
    except OSError:
        pass
    finally:
        srv.close()
    assert res.status in ("ok", "failed")
    assert "NETDENIED" in res.output and got == b""
    assert seen and "--unshare-net" in seen[0]
    argv0 = seen[0]
    assert "--die-with-parent" in argv0
    assert "--new-session" in argv0
    assert "--unshare-pid" in argv0
    # Never the old broad host root bind.
    assert not any(
        argv0[i] == "--ro-bind" and argv0[i + 1] == "/" and argv0[i + 2] == "/"
        for i in range(len(argv0) - 2))


@REQUIRES_BWRAP
def test_real_bwrap_grandchild_timeout_and_cancel_no_late_sentinel(workspace):
    sentinel = workspace / "late_sentinel.txt"
    code = """
import subprocess, sys, time
sentinel = sys.argv[1]
grand = "import time, pathlib; time.sleep(1.4); pathlib.Path(%r).write_text('late')" % sentinel
subprocess.Popen([sys.executable, "-c", grand])
print("spawned", flush=True)
time.sleep(30)
"""
    res = _run_py(workspace, code, sentinel, timeout=0.8)
    assert res.status == "timeout" and res.stopped == "timeout"
    assert res.launched and not res.ok
    time.sleep(1.7)
    assert not sentinel.exists()

    cancel_event = threading.Event()
    timer = threading.Timer(0.5, cancel_event.set)
    timer.start()
    try:
        res2 = _run_py(workspace, code, sentinel, timeout=10,
                       cancel_event=cancel_event)
    finally:
        timer.cancel()
    assert res2.status == "cancelled" and res2.stopped == "cancelled"
    assert not res2.ok
    time.sleep(1.7)
    assert not sentinel.exists()


@REQUIRES_BWRAP
def test_real_bwrap_read_only_holdout_dir(tmp_path, workspace):
    holdout = tmp_path / "holdout"
    holdout.mkdir()
    (holdout / "test_hidden.py").write_text("def test_ok():\n    assert True\n",
                                            encoding="utf-8")
    code = """
import pathlib, sys
hd = pathlib.Path(sys.argv[1])
print("READ", (hd / "test_hidden.py").read_text().splitlines()[0])
try:
    (hd / "tamper.txt").write_text("tamper")
    print("WROTE")
except OSError:
    print("READONLY")
"""
    res = _run_py(workspace, code, holdout, read_only_paths=[holdout])
    assert res.status in ("ok", "failed") and res.rc == 0, res.output + res.error
    assert "READ" in res.output and "READONLY" in res.output
    assert "WROTE" not in res.output
    assert not (holdout / "tamper.txt").exists()


# ---------------------------------------------------------------------------
# macOS Seatbelt profile assertions / mocked strict run
# ---------------------------------------------------------------------------

def _profile_path(path):
    # A Windows path embedded in a Seatbelt string has escaped separators.
    return confinement._seatbelt_canonical(path).replace("\\", "\\\\")


def test_seatbelt_profile_explicit_allowlists_and_network_deny(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    ro = tmp_path / "holdout"
    ro.mkdir()
    private = tmp_path / "private"
    private.mkdir()
    profile = confinement.build_seatbelt_profile(
        workspace=ws, writable_roots=[ws], read_only_paths=[ro],
        private_root=private, runtime_roots=[Path("/usr")])
    assert "(deny network*)" in profile
    assert '(deny file-read* (subpath "/"))' in profile
    assert '(deny file-write* (subpath "/"))' in profile
    # macOS interpreters need ancestor metadata traversal and root-dir read,
    # but content outside the allowlisted roots must remain denied.
    assert "(allow file-read-metadata)" in profile
    assert '(allow file-read* (literal "/"))' in profile
    assert '(allow file-read* (subpath "/"))' not in profile
    ws, ro, private = map(_profile_path, (ws, ro, private))
    assert f'(allow file-read* (subpath "{ws}"))' in profile
    assert f'(allow file-read* file-write* (subpath "{ws}"))' in profile
    assert f'(allow file-read* (subpath "{ro}"))' in profile
    assert f'(allow file-read* file-write* (subpath "{private}"))' in profile
    assert '(allow file-read* (subpath "/"))' not in profile
    assert "(allow network*)" not in profile


def test_seatbelt_probe_resolves_symlinked_temp_and_proves_positive_control(
        tmp_path, monkeypatch):
    """macOS /var -> /private/var: the probe must deny the canonical path and
    verify sandbox-exec itself works before accepting the backend."""
    real = tmp_path / "real-temp"
    real.mkdir()
    link = tmp_path / "link-temp"
    link.symlink_to(real, target_is_directory=True)
    monkeypatch.setattr(confinement.tempfile, "mkdtemp",
                        lambda *a, **k: str(link))
    calls = []

    def fake_run(argv, **kwargs):
        calls.append(list(argv))
        target = str(argv[-1])
        profile = argv[2]
        if target.endswith("allowed.txt"):
            return types.SimpleNamespace(returncode=0,
                                         stdout=b"allowed-probe\n",
                                         stderr=b"")
        # Denied canary: ensure the profile names its canonical real path.
        canonical = Path(target).resolve().as_posix()
        assert f'(literal "{canonical}")' in profile
        return types.SimpleNamespace(returncode=1, stdout=b"", stderr=b"denied")

    monkeypatch.setattr(confinement.subprocess, "run", fake_run)
    confinement._PROBE_CACHE.clear()
    try:
        assert confinement._probe_seatbelt_strict("/usr/bin/sandbox-exec")
    finally:
        confinement._PROBE_CACHE.clear()
    assert len(calls) == 2
    assert (real / "canary.txt").resolve().as_posix() in calls[0][2]

    # If the positive control cannot run, the probe must fail closed.
    calls.clear()
    monkeypatch.setattr(confinement.subprocess, "run", lambda argv,
                        **kw: types.SimpleNamespace(returncode=1,
                                                    stdout=b"", stderr=b"x"))
    confinement._PROBE_CACHE.clear()
    try:
        assert not confinement._probe_seatbelt_strict("/usr/bin/sandbox-exec")
    finally:
        confinement._PROBE_CACHE.clear()


def test_mocked_macos_seatbelt_strict_run_uses_profile(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setattr(confinement, "_platform_name", lambda: "darwin")
    monkeypatch.setattr(confinement, "_is_darwin", lambda: True)
    real_which = confinement.shutil.which
    monkeypatch.setattr(
        confinement.shutil, "which",
        lambda name, *a, **k: "/usr/bin/sandbox-exec"
        if name == "sandbox-exec" else real_which(name, *a, **k))
    monkeypatch.setattr(confinement, "_probe_seatbelt_strict", lambda exe: True)
    seen = {}

    def fake_run(cmd, **kw):
        seen["cmd"] = list(cmd)
        seen["env"] = dict(kw.get("env") or {})
        return 0, "ok", "", 0.01

    monkeypatch.setattr(confinement.proc, "run", fake_run)
    res = confinement.run_confined(
        ["/bin/echo", "hi"], root=ws, timeout=5)
    assert res.status == "ok" and res.backend == "seatbelt"
    cmd = seen["cmd"]
    assert cmd[0] == "/usr/bin/sandbox-exec" and cmd[1] == "-p"
    profile = cmd[2]
    assert "(deny network*)" in profile
    assert '(deny file-read* (subpath "/"))' in profile
    ws_profile = _profile_path(ws)
    assert f'(allow file-read* file-write* (subpath "{ws_profile}"))' in profile
    assert cmd[-2:] == ["/bin/echo", "hi"]
    assert seen["env"]["HOME"] != os.environ.get("HOME")
    assert seen["env"]["PEDC_STRICT_CONFINEMENT"] == "1"


# ---------------------------------------------------------------------------
# Caller integration: refusal/timeout/stopped never pass
# ---------------------------------------------------------------------------

def test_eval_run_tests_status_pins_rootdir_for_external_grader(
        tmp_path, monkeypatch):
    root = tmp_path / "workspace"
    root.mkdir()
    grader = tmp_path / "grader"
    grader.mkdir()
    target = grader / "test_x.py"
    target.write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    task = types.SimpleNamespace(test_cmd="test_x.py", timeout_s=5,
                                 grader_dir=str(grader))
    seen = {}

    def fake_run(cmd, **kw):
        seen["cmd"] = list(cmd)
        seen["kw"] = kw
        return confinement.ConfinedResult(
            status="ok", backend="bwrap", rc=0, output="1 passed",
            launched=True)

    monkeypatch.setattr(confinement, "run_confined", fake_run)
    assert evalrun._run_tests_status(root, task, grader_dir=grader) == (
        True, "")
    cmd = seen["cmd"]
    idx = cmd.index("--rootdir")
    assert Path(cmd[idx + 1]).resolve().as_posix() == root.resolve().as_posix()
    assert target.as_posix() in [arg.replace("\\", "/") for arg in cmd]
    assert seen["kw"]["read_only_paths"] == [grader.resolve()]


def test_eval_run_tests_status_refusal_timeout_unreaped_missing_pytest(
        tmp_path, monkeypatch):
    task = types.SimpleNamespace(test_cmd="tests/test_x.py", timeout_s=5,
                                 grader_dir="")
    monkeypatch.setattr(confinement, "run_confined",
                        lambda *a, **k: _blocked())
    assert evalrun._run_tests_status(tmp_path, task) == (
        False, "confinement-unavailable")
    assert evalrun._run_tests(tmp_path, task) is False
    assert evalrun.isolated_grade(tmp_path, task) is False

    for status in ("timeout", "cancelled", "unreaped", "error"):
        res = confinement.ConfinedResult(
            status=status, backend="bwrap", rc=None if status != "timeout" else -9,
            output="", stopped=status, error="x", launched=status == "timeout")
        monkeypatch.setattr(confinement, "run_confined",
                            lambda *a, _r=res, **k: _r)
        ok, st = evalrun._run_tests_status(tmp_path, task)
        assert ok is False and st in (
            {"timeout"} if status == "timeout" else
            {"confinement-unavailable"})
        assert evalrun.isolated_grade(tmp_path, task) is False

    # Genuinely missing pytest after a confined normal run keeps None.
    missing = confinement.ConfinedResult(
        status="failed", backend="bwrap", rc=1,
        output="No module named pytest", stopped="", launched=True)
    monkeypatch.setattr(confinement, "run_confined",
                        lambda *a, **k: missing)
    assert evalrun._run_tests_status(tmp_path, task) == (
        None, "pytest-unavailable")


_GOOD_REPLY = (
    "--- FILE: shop/pricing.py\n<<<<<<< SEARCH\n"
    "def add_tax(price):\n"
    '    """Return `price` with the sales tax added, rounded to cents."""\n'
    "    return round(price * (1 + TAX_RATE), 2)\n"
    "=======\n"
    "def add_tax(price, rate=TAX_RATE):\n"
    '    """Return `price` with the sales tax added, rounded to cents."""\n'
    "    return round(price * (1 + rate), 2)\n"
    ">>>>>>> REPLACE\n")
_STEPS = [{"action": "read", "file": "shop/pricing.py", "start": 1, "end": 30}]


class _EvalClient:
    def __init__(self, reply, steps):
        self.reply = reply
        self.steps = list(steps)
        self.n = 0
        self.stream_truncated = False
        self.step_truncated = False
        self.stats = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0,
                      "cached_tokens": 0, "by_site": {}}

    def chat_json(self, messages, schema, max_tokens, **kw):
        self.stats["calls"] += 1
        if self.n < len(self.steps):
            action = self.steps[self.n]
            self.n += 1
            return {"reasoning": "r", **action}
        return {"reasoning": "r", "action": "done"}

    def chat(self, messages, max_tokens, **kw):
        self.stats["calls"] += 1
        return self.reply


def test_eval_run_task_confinement_refusal_never_passes(tmp_path, monkeypatch):
    task = next(t for t in evalrun.TASKS if t.id == "py-tax-rate-config")
    cfg = Config()
    cfg.log_events = False
    cfg.sources = {}
    monkeypatch.setattr(confinement, "run_confined", lambda *a, **k: _blocked())
    row = evalrun.run_task(task, _EvalClient(_GOOD_REPLY, _STEPS), cfg, tmp_path)
    assert row["passed"] is False
    assert row["tests_ok"] is False
    assert row["failure"] == "confinement-unavailable"
    assert row["confinement_status"] == "confinement-unavailable"


def test_eval_run_task_timeout_never_passes(tmp_path, monkeypatch):
    task = next(t for t in evalrun.TASKS if t.id == "py-tax-rate-config")
    cfg = Config()
    cfg.log_events = False
    cfg.sources = {}
    timeout_res = confinement.ConfinedResult(
        status="timeout", backend="bwrap", rc=-9, output="",
        stopped="timeout", launched=True)
    monkeypatch.setattr(confinement, "run_confined",
                        lambda *a, **k: timeout_res)
    row = evalrun.run_task(task, _EvalClient(_GOOD_REPLY, _STEPS), cfg, tmp_path)
    assert row["passed"] is False
    assert row["tests_ok"] is False
    assert row["failure"] == "timeout"


def test_benchmark_model_tests_and_holdout_refusal_and_timeout(
        tmp_path, monkeypatch):
    project = tmp_path / "proj"
    project.mkdir()
    (project / "calc.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    (project / "test_calc.py").write_text(
        "from calc import f\n\ndef test_f():\n    assert f() == 1\n",
        encoding="utf-8")
    monkeypatch.setattr(confinement, "run_confined", lambda *a, **k: _blocked())
    model = benchmarks.run_model_tests(project)
    assert model.ok is False and not model.ran
    assert "confinement" in model.output.lower()
    rubric = benchmarks.run_holdout(project, "rpn_expression_calc")
    assert rubric.ok is False and not rubric.ran
    assert all(not c.passed for c in rubric.checks)
    assert "confinement" in rubric.output.lower()

    timeout_res = confinement.ConfinedResult(
        status="timeout", backend="bwrap", rc=-9, output="slow",
        stopped="timeout", launched=True)
    monkeypatch.setattr(confinement, "run_confined",
                        lambda *a, **k: timeout_res)
    model_t = benchmarks.run_model_tests(project)
    assert model_t.ok is False and "timed out" in model_t.output.lower()
    rubric_t = benchmarks.run_holdout(project, "rpn_expression_calc")
    assert rubric_t.ok is False
    assert all(not c.passed for c in rubric_t.checks)
    assert "timed out" in rubric_t.output.lower()


def test_benchmark_rubric_tests_ok_and_task_fail_closed(tmp_path, monkeypatch):
    monkeypatch.setattr(confinement, "run_confined", lambda *a, **k: _blocked())
    assert benchmarks._rubric_tests_ok(tmp_path, "tests/test_x.py") is False
    monkeypatch.setattr(
        confinement, "run_confined",
        lambda *a, **k: confinement.ConfinedResult(
            status="timeout", backend="bwrap", rc=-9, output="",
            stopped="timeout", launched=True))
    assert benchmarks._rubric_tests_ok(tmp_path, "tests/test_x.py") is False
    monkeypatch.setattr(
        confinement, "run_confined",
        lambda *a, **k: confinement.ConfinedResult(
            status="unreaped", backend="bwrap", rc=None, output="",
            stopped="unreaped", launched=True))
    assert benchmarks._rubric_tests_ok(tmp_path, "tests/test_x.py") is False

    # run_rubric_task: confinement refusal must yield passed=False and an
    # explicit confinement error, never a None-as-pass.
    task = types.SimpleNamespace(
        id="r", prompt="make pricing return 2", task="make pricing return 2",
        expect={"pricing.py": ["return 2"]}, forbid={}, kind="edit",
        answer_has=(), answer_lacks=(), test_cmd="tests/test_r.py")
    cfg = Config()
    cfg.log_events = False
    cfg.log_sessions = False
    cfg.sources = {}
    monkeypatch.setattr(confinement, "run_confined", lambda *a, **k: _blocked())
    monkeypatch.setattr(
        loop, "run_task",
        lambda *a, **k: types.SimpleNamespace(
            applied=True, results=[types.SimpleNamespace(ok=True, fuzzy=False)],
            reply="", steps=[], findings=[], results_=None, changed=[]))
    row = benchmarks.run_rubric_task(
        task, cfg, types.SimpleNamespace(stats={}),
        files={"pricing.py": "def f():\n    return 2\n"})
    assert row["passed"] is False
    assert row["first_apply_clean"] is False
    assert "confinement" in row["error"].lower()


def test_scaffold_strict_import_smoke_git_and_verify_fail_closed(
        tmp_path, monkeypatch):
    tmp = tmp_path / "proj"
    tmp.mkdir()
    (tmp / "main.py").write_text("x = 1\n", encoding="utf-8")
    plan = scaffold.Plan("p", "y", files=[
        scaffold.PlannedFile("main.py", "")], spec=scaffold.Spec("y"))

    monkeypatch.setattr(confinement, "run_confined", lambda *a, **k: _blocked())
    err = scaffold._first_import_error(tmp, plan, strict=True)
    assert err is not None and "confinement" in err.lower()
    ok, out, timed_out, rc = scaffold._smoke_run_detail(
        tmp, "main.py", 1, strict=True)
    assert ok is False and rc is None
    assert "confinement" in out.lower()
    assert scaffold._ensure_git_repo(tmp, strict=True) is False

    timeout_res = confinement.ConfinedResult(
        status="timeout", backend="bwrap", rc=-9, output="",
        stopped="timeout", launched=True)
    monkeypatch.setattr(confinement, "run_confined",
                        lambda *a, **k: timeout_res)
    ok_t, out_t, timed_t, rc_t = scaffold._smoke_run_detail(
        tmp, "main.py", 1, strict=True)
    assert ok_t is False and timed_t is True and rc_t is None
    assert "timed out" in out_t.lower()

    # verify_and_fix strict mode threads strict into run_verify and fails
    # closed without passing/repairing a confinement refusal.
    calls = []
    monkeypatch.setattr(
        loop, "run_verify",
        lambda root, cmd, **kw: calls.append(kw) or (
            False, "(verification blocked: confinement-unavailable: x)"))
    fixes = []
    monkeypatch.setattr(scaffold, "_fix_from_output",
                        lambda *a, **k: fixes.append(1) or 1)
    idx = types.SimpleNamespace(root=tmp)
    cfg = Config()
    setattr(cfg, "strict_confinement", True)
    passed, detail = scaffold.verify_and_fix(
        None, cfg, idx, ["main.py"], "p", None, explicit_cmd="pytest -q",
        smoke=False, rounds=2)
    assert passed is False
    assert "confinement" in detail.lower()
    assert fixes == []
    assert calls and calls[0].get("strict") is True


def test_loop_run_verify_strict_refusal_timeout_cancelled(
        tmp_path, monkeypatch):
    cfg = Config()
    cfg.log_events = False
    monkeypatch.setattr(confinement, "run_confined", lambda *a, **k: _blocked())
    ok, out = loop.run_verify(tmp_path, "python -c 'pass'", cfg=cfg,
                              strict=True)
    assert ok is False
    assert "blocked" in out.lower() or "confinement" in out.lower()

    for status, expected in (("timeout", "timed out"),
                             ("cancelled", "confinement"),
                             ("unreaped", "confinement"),
                             ("error", "confinement")):
        res = confinement.ConfinedResult(
            status=status, backend="bwrap",
            rc=-9 if status == "timeout" else None, output="",
            stopped=status, error="boom", launched=status == "timeout")
        monkeypatch.setattr(confinement, "run_confined",
                            lambda *a, _r=res, **k: _r)
        ok2, out2 = loop.run_verify(tmp_path, "python -c 'pass'", cfg=cfg,
                                    strict=True)
        assert ok2 is False
        assert expected in out2.lower() or "confinement" in out2.lower()


def test_testsel_and_tool_execution_strict_refusal_never_launch(
        tmp_path, monkeypatch):
    cfg = Config()
    cfg.allow_shell = True
    setattr(cfg, "strict_confinement", True)
    monkeypatch.setattr(tools_pkg, "_run_gate", lambda *a, **k: "")
    monkeypatch.setattr(confinement, "run_confined", lambda *a, **k: _blocked())
    ok, out = testsel.run_command(tmp_path, cfg, "python -m pytest -q")
    assert ok is False and "confinement" in out.lower()

    # tool_run strict branch: blocked confinement yields an ERROR, no host
    # subprocess and no background/async start.
    monkeypatch.setattr(
        execution_mod, "_approve_command",
        lambda cfg, cmd, root: (["pytest", "-q"], ""))
    monkeypatch.setattr(
        execution_mod.security, "approve_local_service_command",
        lambda *a, **k: ((), ""))
    monkeypatch.setattr(
        execution_mod.security, "select_command_external_rw_paths",
        lambda *a, **k: ())
    monkeypatch.setattr(
        execution_mod.security, "collect_external_write_roots",
        lambda *a, **k: ())
    idx = types.SimpleNamespace(root=tmp_path, files={})
    out2 = execution_mod.tool_run(idx, cfg, "pytest -q")
    assert out2.startswith("ERROR:") and "confinement" in out2.lower()
    out3 = execution_mod.tool_run(idx, cfg, "pytest -q", background=True)
    assert "background" in out3.lower() and "disabled" in out3.lower()


@REQUIRES_BWRAP
def test_strict_git_init_succeeds_inside_confinement(tmp_path, monkeypatch):
    if not confinement.shutil.which("git"):
        pytest.skip("git unavailable")
    cfg = Config()
    setattr(cfg, "strict_confinement", True)
    root = tmp_path / "git-proj"
    root.mkdir()
    assert scaffold._ensure_git_repo(root, cfg=cfg) is True
    assert (root / ".git").is_dir()


@REQUIRES_BWRAP
def test_real_bwrap_workspace_symlinks_cannot_pull_host_files(tmp_path,
                                                              workspace):
    """Regression WP9629-F1: untrusted workspace symlinks (including a fake
    workspace .venv/bin/python) must never cause external host files to be
    ro-bind mounted or read, writable or workspace_read_only."""
    fake_home = tmp_path / "fakehome"
    (fake_home / ".ssh").mkdir(parents=True)
    secret = fake_home / ".ssh" / "id_rsa"
    secret.write_text("HOST_SECRET_SENTINEL", encoding="utf-8")
    source_ref = tmp_path / "reference" / "canary.txt"
    source_ref.parent.mkdir()
    source_ref.write_text("REFERENCE_SECRET", encoding="utf-8")

    venv_bin = workspace / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    ws_python = venv_bin / "python"
    ws_python.symlink_to(secret)
    ws_python3 = venv_bin / "python3"
    ws_python3.symlink_to(secret)
    evil_argv0 = workspace / "evil-python"
    evil_argv0.symlink_to(secret)
    source_link = workspace / "source-link"
    source_link.symlink_to(source_ref)

    code = """
import sys
for p in sys.argv[1:]:
    try:
        data = open(p).read()
        print("LEAK", p, data[:40])
    except OSError:
        print("DENIED", p)
"""
    targets = [ws_python, ws_python3, evil_argv0, source_link]
    for read_only in (False, True):
        res = _run_py(workspace, code, *targets,
                      workspace_read_only=read_only)
        assert res.ok, res.output + res.error
        assert "LEAK" not in res.output
        assert res.output.count("DENIED") == len(targets)
        assert "HOST_SECRET_SENTINEL" not in res.output
        assert "REFERENCE_SECRET" not in res.output

    # Workspace argv[0] symlink to the secret cannot run/mount the host file.
    for argv0 in (ws_python, evil_argv0):
        res = confinement.run_confined(
            [str(argv0), "-c", "print('SHOULD_NOT_RUN')"],
            root=workspace, timeout=10)
        assert not res.ok
        assert "SHOULD_NOT_RUN" not in res.output
        assert "HOST_SECRET_SENTINEL" not in (res.output + res.error)


def test_seatbelt_profile_workspace_read_only_writable_roots_and_guarded(
        tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    inner = ws / "tests"
    inner.mkdir()
    (ws / ".git").mkdir()
    (ws / ".pedacito").mkdir()
    (ws / "pedacito.toml").write_text("x = 1\n", encoding="utf-8")
    extra = tmp_path / "extra"
    extra.mkdir()
    outside_ro = tmp_path / "grader"
    outside_ro.mkdir()
    private = tmp_path / "private"
    private.mkdir()

    # workspace_read_only=True excludes workspace from write allows and
    # explicitly denies writes even if caller passed it in writable_roots.
    profile_ro = confinement.build_seatbelt_profile(
        workspace=ws, writable_roots=[ws, extra],
        read_only_paths=[], private_root=private,
        runtime_roots=[Path("/usr")], workspace_read_only=True)
    ws_sp = _profile_path(ws)
    extra_sp = _profile_path(extra)
    private_sp = _profile_path(private)
    assert f'(allow file-read* file-write* (subpath "{ws_sp}"))' not in profile_ro
    assert f'(allow file-read* file-write* (subpath "{extra_sp}"))' in profile_ro
    assert f'(allow file-read* file-write* (subpath "{private_sp}"))' in profile_ro
    assert f'(deny file-write* (subpath "{ws_sp}"))' in profile_ro

    # Respect caller writable_roots exactly (no implicit workspace write).
    profile_empty = confinement.build_seatbelt_profile(
        workspace=ws, writable_roots=[], read_only_paths=[],
        private_root=private, runtime_roots=[Path("/usr")])
    assert f'(allow file-read* file-write* (subpath "{ws_sp}"))' not in profile_empty
    assert f'(allow file-read* file-write* (subpath "{private_sp}"))' in profile_empty

    # Inner read-only paths and existing guarded workspace paths get trailing
    # deny-write rules after the workspace write allow.
    profile_inner = confinement.build_seatbelt_profile(
        workspace=ws, writable_roots=[ws, extra],
        read_only_paths=[inner, outside_ro], private_root=private,
        runtime_roots=[Path("/usr")])
    allow_ws_line = f'(allow file-read* file-write* (subpath "{ws_sp}"))'
    assert allow_ws_line in profile_inner
    assert f'(allow file-read* (subpath "{_profile_path(inner)}"))' in profile_inner
    for p in (inner, outside_ro, ws / ".git", ws / ".pedacito",
              ws / "pedacito.toml"):
        sp = _profile_path(Path(os.path.realpath(p)))
        deny_line = f'(deny file-write* (subpath "{sp}"))'
        assert deny_line in profile_inner, deny_line
        assert profile_inner.index(deny_line) > profile_inner.index(
            allow_ws_line if p != outside_ro else '(deny file-write* (subpath "/"))')


def test_fix_import_errors_strict_confinement_failure_does_not_chat(
        tmp_path, monkeypatch):
    plan = scaffold.Plan("p", "y", files=[
        scaffold.PlannedFile("main.py", "")], spec=scaffold.Spec("y"))
    (tmp_path / "main.py").write_text("x = 1\n", encoding="utf-8")
    class _Client:
        def __init__(self):
            self.calls = 0
        def chat(self, *a, **k):
            self.calls += 1
            return "--- FILE: main.py\n"
    cfg = Config()
    setattr(cfg, "strict_confinement", True)
    idx = types.SimpleNamespace(root=tmp_path)
    for message in (
            "(could not run import check: confinement-unavailable: blocked)",
            "(could not run import check: strict confinement timed out)",
            "(could not run import check: confinement error: launch failed)"):
        client = _Client()
        monkeypatch.setattr(scaffold, "_run_import_check",
                            lambda *a, _m=message, **k: _m)
        fixed = scaffold.fix_import_errors(
            client, cfg, idx, plan, None, verbose=False, rounds=3)
        assert fixed == 0 and client.calls == 0, message

    # Also through the actual strict _first_import_error -> run_confined path.
    client = _Client()
    monkeypatch.setattr(confinement, "run_confined", lambda *a, **k: _blocked())
    fixed = scaffold.fix_import_errors(
        client, cfg, idx, plan, None, verbose=False, rounds=3)
    assert fixed == 0 and client.calls == 0


@REQUIRES_BWRAP
def test_real_bwrap_symlinked_venv_chain_admits_only_narrow_targets(
        tmp_path, workspace):
    """Regression: a venv whose python symlink goes through ~/.local/bin to a
    base interpreter (like the project .venv) must execute inside bwrap, and
    only the symlink alias/final target may be admitted -- never sibling
    personal files under ~/.local or ~/.ssh."""
    base = Path(os.path.realpath(sys.executable))
    fake_home = tmp_path / "fakehome"
    local_bin = fake_home / ".local" / "bin"
    local_bin.mkdir(parents=True)
    ssh_dir = fake_home / ".ssh"
    ssh_dir.mkdir()
    ssh_canary = ssh_dir / "id_rsa"
    ssh_canary.write_text("FAKE_SSH_KEY", encoding="utf-8")
    local_canary = fake_home / ".local" / "personal.txt"
    local_canary.write_text("FAKE_LOCAL_PERSONAL", encoding="utf-8")
    # Mirror the project .venv chain:
    #   venv/bin/python -> python3.12 -> fake_home/.local/bin/python3.12
    #     -> <base interpreter>
    alias_link = local_bin / "python3.12"
    alias_link.symlink_to(base)
    venv_dir = tmp_path / "fake-venv"
    venv_bin = venv_dir / "bin"
    venv_bin.mkdir(parents=True)
    (venv_dir / "pyvenv.cfg").write_text(
        f"home = {base.parent}\ninclude-system-site-packages = false\n"
        f"version = {sys.version_info.major}.{sys.version_info.minor}\n",
        encoding="utf-8")
    (venv_bin / "python3.12").symlink_to(alias_link)
    (venv_bin / "python").symlink_to("python3.12")
    (venv_bin / "python3").symlink_to("python3.12")

    code = """
import json, os, pathlib, sys
print(json.dumps({"prefix": sys.prefix, "executable": sys.executable}))
for p in sys.argv[1:]:
    try:
        open(p).read()
        print("LEAK", p)
    except OSError:
        print("DENIED", p)
"""
    res = confinement.run_confined(
        [str(venv_bin / "python"), "-c", code, ssh_canary, local_canary],
        root=workspace, timeout=15)
    assert res.ok, res.output + res.error
    data = json.loads(res.output.splitlines()[0])
    assert Path(data["prefix"]) == venv_dir.resolve()
    assert res.output.count("DENIED") == 2 and "LEAK" not in res.output


@REQUIRES_BWRAP
def test_strict_run_verify_real_bwrap_success(tmp_path):
    cfg = Config()
    cfg.log_events = False
    ok, out = loop.run_verify(
        tmp_path, f'"{sys.executable}" -c "print(123)"', cfg=cfg, strict=True)
    assert ok is True and "123" in out


@REQUIRES_BWRAP
def test_strict_testsel_real_bwrap_runs_pytest(tmp_path):
    cfg = Config()
    cfg.allow_shell = True
    cfg.log_events = False
    setattr(cfg, "strict_confinement", True)
    (tmp_path / "test_ok.py").write_text(
        "def test_ok():\n    assert True\n", encoding="utf-8")
    ok, out = testsel.run_command(
        tmp_path, cfg, f'"{sys.executable}" -m pytest -q')
    assert ok is True and "1 passed" in out


def test_tool_run_test_and_polyglot_strict_refusal_never_launch(
        tmp_path, monkeypatch):
    cfg = Config()
    cfg.allow_shell = True
    cfg.log_events = False
    setattr(cfg, "strict_confinement", True)
    (tmp_path / "test_ok.py").write_text(
        "def test_ok():\n    assert True\n", encoding="utf-8")
    monkeypatch.setattr(
        execution_mod, "_pkg_call",
        lambda name, *a, **k: "" if name != "_emit_test_result" else None)
    monkeypatch.setattr(confinement, "run_confined", lambda *a, **k: _blocked())
    idx = types.SimpleNamespace(root=tmp_path, files={})
    out = execution_mod.tool_run_test(idx, cfg, "test_ok.py")
    assert out.startswith("ERROR:") and "confinement" in out.lower()
    out2 = execution_mod._run_polyglot_test(
        tmp_path, cfg, ["python", "-m", "pytest"], "py", "pytest")
    assert out2.startswith("ERROR:") and "confinement" in out2.lower()
    out3 = execution_mod._run_polyglot_test(
        tmp_path, cfg, ["node", "--test", "x.test.js"], "js", "node --test")
    assert out3.startswith("ERROR:") and "confinement" in out3.lower()
