"""WP-91000 Plan 01B Slice 1B-C: --protect-config split desktop tests.

Contract under test (Slice 1B-A backend + 1B-B frontend):

* ``pdc --instance <name> --protect-config gui [project]`` on Linux/macOS runs
  a thin UNCONFINED PySide6 native desktop shell (QtWebEngine Chromium sandbox
  intact: zero ``--no-sandbox``, zero SIGTRAP) that spawns a confined backend
  server child (``PEDACITO_GUI_BACKEND=1`` + ``PEDACITO_PROTECT_CONFIG=1``)
  carrying the OS confinement (Landlock on Linux).  The backend child's
  confinement is inherited by every agent turn/tool/shell/MCP/subagent.
* Agent/subprocess writes to the protected ``config.toml`` remain kernel-denied
  (EACCES / ProtectedConfigError) with the config bytes unchanged, while the
  authorized owner path (settings UI / external roots) still persists.
* Owner endpoints (GET /api/settings, POST /api/security/ack,
  POST /api/external/roots) answer promptly with explicit ok/detail payloads
  under the confined backend - never hanging or dead-clicking.
* Windows keeps the fail-closed ``win_restricted`` refusal; the split helpers
  stay Windows-portable (no POSIX-only top-level imports).

Real-process integration tests launch the actual CLI in a temp isolated
HOME/XDG + project and inspect the live child through ``/proc``.  They skip
cleanly when Landlock / PySide6 (in the child environment) are unavailable.
"""

from __future__ import annotations

import ast
import json
import os
import re
import site
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from pedacito import fileio, isolation  # noqa: E402
from pedacito.gui import desktop as desktop_mod  # noqa: E402
from pedacito.gui import server as gui_server  # noqa: E402

IS_LINUX = sys.platform.startswith("linux")
IS_MACOS = sys.platform == "darwin"
_HAS_PYSIDE6 = desktop_mod.desktop_available()[0]
requires_pyside6 = pytest.mark.skipif(
    not _HAS_PYSIDE6,
    reason="PySide6 desktop extra is not installed in this environment")

try:
    from pedacito import sandbox_linux
    _LANDLOCK_ABI = sandbox_linux.landlock_abi_version() if IS_LINUX else 0
except Exception:  # pragma: no cover - defensive
    _LANDLOCK_ABI = 0
requires_landlock = pytest.mark.skipif(
    not (IS_LINUX and _LANDLOCK_ABI >= 1),
    reason="Linux Landlock (ABI >= 1) required for OS protect-config tests")
requires_procfs = pytest.mark.skipif(
    not (IS_LINUX and Path("/proc").is_dir()),
    reason="/proc child inspection requires Linux procfs")

INSTANCE_NAME = "wp91000split"
FP64 = "ab" * 32  # a valid 64-hex-digit security-ack fingerprint
_SPLIT_URL_RE = re.compile(r"http://127\.0\.0\.1:(\d+)/?")


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #

def _usersite_paths() -> list[str]:
    out: list[str] = []
    try:
        for path in (site.getusersitepackages(),):
            if path and os.path.isdir(path):
                out.append(path)
    except Exception:
        pass
    return out


def _child_pythonpath() -> str:
    return os.pathsep.join([str(ROOT), *_usersite_paths()])


def _isolated_env(tmp: Path, *, instances_dir: Path | None = None,
                  qt_offscreen: bool = False) -> dict[str, str]:
    """A bare, hermetic environment: temp HOME/XDG, repo + user-site on
    PYTHONPATH (so PySide6 resolves even with HOME redirected), no TMPDIR."""
    home = tmp / "home"
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_STATE_HOME": str(home / ".local" / "state"),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "XDG_DATA_HOME": str(home / ".local" / "share"),
        "PYTHONPATH": _child_pythonpath(),
        "LANG": "C.UTF-8",
        "PEDACITO_CHECK_FOR_UPDATES": "0",
    }
    if instances_dir is not None:
        env["PEDACITO_INSTANCES_DIR"] = str(instances_dir)
    if qt_offscreen:
        env["QT_QPA_PLATFORM"] = "offscreen"
    return env


_PYSIDE6_CHILD_OK: bool | None = None


def _pyside6_importable_in_child_env(tmp: Path) -> bool:
    """True when a bare child env (temp HOME) can import PySide6 QtWebEngine."""
    global _PYSIDE6_CHILD_OK
    if _PYSIDE6_CHILD_OK is None:
        env = _isolated_env(tmp, qt_offscreen=True)
        try:
            done = subprocess.run(
                [sys.executable, "-c", "import PySide6.QtWebEngineWidgets"],
                env=env, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=60)
            _PYSIDE6_CHILD_OK = done.returncode == 0
        except Exception:
            _PYSIDE6_CHILD_OK = False
    return _PYSIDE6_CHILD_OK


def _http(method: str, url: str, *, body: dict | None = None,
          timeout: float = 20.0) -> tuple[int, dict]:
    """One loopback HTTP request with a hard timeout; never hangs longer.
    4xx/5xx responses are returned as ``(status, body)`` (the GUI answers
    refusals with ``{"ok": false, "detail": ...}``, which must be asserted,
    not raised)."""
    data = json.dumps(body if body is not None else {}).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            status = int(getattr(resp, "status", resp.code))
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        status = int(exc.code)
    try:
        parsed = json.loads(raw.decode("utf-8")) if raw else {}
    except ValueError:
        parsed = {"_raw": raw[:200].decode("utf-8", "replace")}
    if not isinstance(parsed, dict):
        parsed = {"_value": parsed}
    return status, parsed


def _wait_for(predicate, timeout: float, interval: float = 0.25) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


def _proc_entries():
    for entry in Path("/proc").iterdir():
        if entry.name.isdigit():
            yield entry


def _find_backend_children(ppid: int) -> list[dict]:
    """Live children of `ppid` carrying the split-backend env markers."""
    out: list[dict] = []
    for entry in _proc_entries():
        pid = int(entry.name)
        if pid == ppid:
            continue
        try:
            stat = (entry / "stat").read_text(encoding="utf-8",
                                              errors="replace")
            ppid_of = int(stat.rsplit(")", 1)[-1].split()[1])
            environ = (entry / "environ").read_bytes().decode(
                "utf-8", "replace")
            cmdline = (entry / "cmdline").read_bytes().decode(
                "utf-8", "replace")
            status = (entry / "status").read_text(encoding="utf-8",
                                                  errors="replace")
        except OSError:
            continue
        if ppid_of != ppid:
            continue
        env_map = dict(kv.split("=", 1) for kv in environ.split("\0")
                       if "=" in kv)
        if isolation.ENV_GUI_BACKEND not in env_map:
            continue
        no_new_privs = ""
        for line in status.splitlines():
            if line.startswith("NoNewPrivs:"):
                no_new_privs = line.split(":", 1)[1].strip()
        out.append({
            "pid": pid,
            "gui_backend": env_map.get(isolation.ENV_GUI_BACKEND),
            "protect_config": env_map.get(isolation.ENV_PROTECT_CONFIG),
            "wrapped": env_map.get(isolation.ENV_PROTECT_CONFIG_WRAPPED),
            "instance": env_map.get("PEDACITO_INSTANCE", ""),
            "chromium_flags": env_map.get("QTWEBENGINE_CHROMIUM_FLAGS", ""),
            "no_new_privs": no_new_privs,
            "cmdline": cmdline.replace("\0", " ").strip(),
        })
    return out


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(int(pid), 0)
    except (ProcessLookupError, PermissionError):
        return False
    except OSError:
        return False
    try:
        raw = Path(f"/proc/{int(pid)}/stat").read_text(encoding="utf-8")
        if raw.rsplit(")", 1)[-1].split()[0] == "Z":
            return False
    except OSError:
        pass
    return True


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture(autouse=True)
def _reset_split_state():
    """Never leak protect-config/isolation/desktop state across tests."""
    def _reset() -> None:
        try:
            isolation.reset_protect_config()
        except Exception:
            pass
        try:
            isolation.reset_isolation_state(cleanup=False)
        except Exception:
            pass
        desktop_mod._WINDOWS.clear()
        desktop_mod._SHUTDOWN_BRIDGE = None
        desktop_mod._QT_MAIN_THREAD = None
        desktop_mod._QT_LOOP_RUNNING = False
        desktop_mod._ACTIVE_BRIDGE = None
        desktop_mod._ACTIVE_CAPABILITIES = None
        desktop_mod._ACTIVE_BROWSER_PROFILE = None
        desktop_mod._LAST_LAUNCH_ERROR = ""

    _reset()
    yield
    _reset()


def _launch_split_cli(tmp: Path, *, proj: Path,
                      browser_only: bool, qt_offscreen: bool) -> subprocess.Popen:
    env = _isolated_env(tmp, instances_dir=tmp / "instances",
                        qt_offscreen=qt_offscreen)
    argv = [sys.executable, "-m", "pedacito", "--instance", INSTANCE_NAME,
            "--protect-config", "gui", str(proj), "--no-open"]
    if browser_only:
        argv.append("--browser")
    log = (tmp / "parent.log").open("w", encoding="utf-8")
    return subprocess.Popen(
        argv, env=env, cwd=str(proj), stdin=subprocess.DEVNULL,
        stdout=log, stderr=subprocess.STDOUT, start_new_session=True)


def _wait_split_url(tmp: Path, proc: subprocess.Popen,
                    timeout: float = 90.0) -> str:
    def _found() -> bool:
        text = (tmp / "parent.log").read_text(encoding="utf-8",
                                              errors="replace")
        return bool(_SPLIT_URL_RE.search(text))

    if not _wait_for(_found, timeout):
        tail = (tmp / "parent.log").read_text(encoding="utf-8",
                                              errors="replace")[-2000:]
        pytest.fail(f"split backend URL never appeared (rc={proc.poll()}):\n{tail}")
    text = (tmp / "parent.log").read_text(encoding="utf-8",
                                          errors="replace")
    match = _SPLIT_URL_RE.search(text)
    assert match, text[-2000:]
    return match.group(0)


def _kill_tree(proc: subprocess.Popen) -> None:
    """Best-effort cleanup for a split parent that outlived its test."""
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except (OSError, ProcessLookupError):
        try:
            proc.kill()
        except Exception:
            pass
    try:
        proc.wait(timeout=10)
    except Exception:
        pass


# --------------------------------------------------------------------------- #
# A) split-helper unit tests (no OS boundary, no display)
# --------------------------------------------------------------------------- #

def test_split_support_is_linux_and_macos_only():
    assert isolation.split_gui_protect_config_supported("linux") is True
    assert isolation.split_gui_protect_config_supported("darwin") is True
    assert isolation.split_gui_protect_config_supported("win32") is False
    assert isolation.split_gui_protect_config_supported("windows") is False
    expected = IS_LINUX or IS_MACOS  # this host (split backend: Landlock/Seatbelt)
    assert isolation.split_gui_protect_config_supported() is expected


def test_split_helper_surface_is_stable():
    """The landed Plan 01B API surface must stay exported."""
    for name in ("ENV_GUI_BACKEND", "ENV_PROTECT_CONFIG_WRAPPED",
                 "is_gui_backend_process", "is_protect_config_wrapped",
                 "split_gui_protect_config_supported",
                 "defer_protect_config_for_split_gui",
                 "split_gui_protect_config_plan",
                 "wrap_protect_config_argv",
                 "protect_config_requires_wrapper",
                 "process_group_spawn_kwargs", "terminate_process_group"):
        assert hasattr(isolation, name), f"isolation.{name} missing"
    assert isolation.ENV_GUI_BACKEND == "PEDACITO_GUI_BACKEND"
    assert isolation.ENV_PROTECT_CONFIG_WRAPPED == "PEDACITO_PROTECT_CONFIG_WRAPPED"
    for name in ("_split_backend_argv", "_split_backend_env",
                 "_BackendProcessHandle", "_run_split_backend"):
        assert hasattr(gui_server, name), f"gui.server.{name} missing"


def test_env_flag_helpers_parse_true_values():
    for value in ("1", "true", "YES", "on"):
        assert isolation.is_gui_backend_process(
            {isolation.ENV_GUI_BACKEND: value}) is True
        assert isolation.is_protect_config_wrapped(
            {isolation.ENV_PROTECT_CONFIG_WRAPPED: value}) is True
    for value in ("", "0", "false", "no", "off"):
        assert isolation.is_gui_backend_process(
            {isolation.ENV_GUI_BACKEND: value}) is False
    assert isolation.is_gui_backend_process({}) is False
    assert isolation.is_protect_config_wrapped({}) is False


def test_defer_protect_config_for_split_gui_matrix():
    gui_args = SimpleNamespace(cmd="gui")
    ask_args = SimpleNamespace(cmd="ask")
    # Unconfined parent GUI + protect requested -> defer to the child.
    assert isolation.defer_protect_config_for_split_gui(
        gui_args, protect_config=True, env={}, platform="linux") is True
    assert isolation.defer_protect_config_for_split_gui(
        gui_args, protect_config=False,
        env={isolation.ENV_PROTECT_CONFIG: "1"}, platform="linux") is True
    # The spawned backend child must NOT defer again (it applies confinement).
    assert isolation.defer_protect_config_for_split_gui(
        gui_args, protect_config=True,
        env={isolation.ENV_GUI_BACKEND: "1"}, platform="linux") is False
    # Non-GUI commands keep the single-process confined behavior.
    assert isolation.defer_protect_config_for_split_gui(
        ask_args, protect_config=True, env={}, platform="linux") is False
    # No protect request -> nothing to defer.
    assert isolation.defer_protect_config_for_split_gui(
        gui_args, protect_config=False, env={}, platform="linux") is False
    # Isolated runs keep their existing single-process boundary.
    assert isolation.defer_protect_config_for_split_gui(
        gui_args, protect_config=True, env={}, platform="linux",
        isolated=True) is False
    # Windows never splits: win_restricted stays fail-closed.
    assert isolation.defer_protect_config_for_split_gui(
        gui_args, protect_config=True, env={}, platform="win32") is False


@pytest.mark.skipif(not IS_LINUX, reason="Landlock backend on Linux host")
def test_enforce_after_parse_defers_parent_without_protecting_it(tmp_path):
    """The CLI parent GUI shell defers: no protected paths, no OS boundary."""
    args = SimpleNamespace(cmd="gui", config=None, port=0,
                           project=None, root=None, paths=None)
    result = isolation.enforce_after_parse(
        args, ["gui"], protect_config=True,
        env=_isolated_env(tmp_path))
    assert result.get("protect_config") is True
    assert result.get("protect_config_deferred") is True
    assert result.get("split_protect_config") is True
    # The parent stays UNCONFINED: logical protection was not configured and
    # no Landlock/NoNewPrivs boundary was applied to this process.
    assert isolation.protected_config_paths() == ()
    assert isolation._PROTECT_STATE.active is False


def test_split_backend_argv_construction():
    argv = gui_server._split_backend_argv(
        0, True, "/tmp/proj", "", browser_only=False)
    assert argv[0] == sys.executable
    assert argv[1:4] == ["-m", "pedacito", "gui"]
    assert "/tmp/proj" in argv
    assert "--port" in argv and argv[argv.index("--port") + 1] == "0"
    # The confined backend never opens a browser or desktop shell.
    assert "--no-open" in argv
    assert "--browser" not in argv
    argv2 = gui_server._split_backend_argv(
        8123, False, None, "builder", browser_only=True)
    assert "--browser" in argv2
    assert "--no-open" in argv2
    assert str(8123) == argv2[argv2.index("--port") + 1]
    # Never weaken the Chromium sandbox at spawn time.
    for item in argv + argv2:
        assert "--no-sandbox" not in str(item)


def test_split_backend_env_marks_confined_child(monkeypatch):
    monkeypatch.setattr(
        os, "environ",
        {"PATH": "/usr/bin:/bin",
         isolation.ENV_PROTECT_CONFIG_WRAPPED: "1"})
    # Named identity propagates through PEDACITO_INSTANCE.
    monkeypatch.setattr(
        "pedacito.instances.frozen_identity",
        lambda: SimpleNamespace(kind="named", name="wp91000x"))
    env = gui_server._split_backend_env()
    assert env[isolation.ENV_PROTECT_CONFIG] == "1"
    assert env[isolation.ENV_GUI_BACKEND] == "1"
    assert isolation.ENV_PROTECT_CONFIG_WRAPPED not in env
    assert env["PEDACITO_INSTANCE"] == "wp91000x"
    # Personal identity adds no instance marker.
    monkeypatch.setattr(
        "pedacito.instances.frozen_identity",
        lambda: SimpleNamespace(kind="personal", name=""))
    env2 = gui_server._split_backend_env()
    assert env2[isolation.ENV_GUI_BACKEND] == "1"
    assert "PEDACITO_INSTANCE" not in env2


class _FakeProc:
    def __init__(self, pid: int = 4242, rc=None):
        self.pid = pid
        self._rc = rc
        self.terminated = 0
        self.killed = 0
        self.waited = 0

    def poll(self):
        return self._rc

    def wait(self, timeout=None):
        self.waited += 1
        return self._rc

    def terminate(self):
        self.terminated += 1
        self._rc = -15

    def kill(self):
        self.killed += 1
        self._rc = -9


def test_backend_process_handle_shape_and_shutdown(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(
        isolation, "terminate_process_group",
        lambda proc, **kw: calls.append("terminate") or 0)
    proc = _FakeProc(pid=99, rc=None)
    handle = gui_server._BackendProcessHandle(proc, "http://127.0.0.1:4321/")
    assert handle.already_serving is True
    assert handle.server_address == ("127.0.0.1", 4321)
    assert handle.url == "http://127.0.0.1:4321/"
    handle.serve_forever()          # waits on the child, never serves locally
    assert proc.waited >= 1
    handle.shutdown()
    handle.server_close()
    assert calls == ["terminate", "terminate"]


def test_wrap_protect_config_argv_landlock_is_in_process():
    """Landlock confines the child in-process: argv stays unchanged."""
    if not (IS_LINUX and _LANDLOCK_ABI >= 1):
        pytest.skip("Linux Landlock required")
    cfg = Path("/tmp/wp91000-config.toml")
    argv, detail = isolation.wrap_protect_config_argv(
        [sys.executable, "-m", "pedacito", "gui"],
        write_roots=[Path("/tmp/wp91000-proj")],
        protected_paths=(cfg,), backend="landlock")
    assert argv == [sys.executable, "-m", "pedacito", "gui"]
    assert "in-process" in detail


def test_wrap_protect_config_argv_seatbelt_needs_sandbox_exec(monkeypatch):
    """The macOS wrapper fails closed when sandbox-exec is missing."""
    monkeypatch.setattr(
        isolation, "select_backend",
        lambda mode, **kw: SimpleNamespace(backend="seatbelt"))
    monkeypatch.setattr(isolation.shutil, "which", lambda name: None)
    with pytest.raises(isolation.IsolationUnsupportedError) as excinfo:
        isolation.wrap_protect_config_argv(
            [sys.executable, "-m", "pedacito", "gui"],
            write_roots=[Path("/tmp/p")],
            protected_paths=(Path("/tmp/c/config.toml"),),
            backend="seatbelt")
    assert "sandbox-exec" in str(excinfo.value)


def test_wrap_protect_config_argv_bwrap_readonly_binds(monkeypatch, tmp_path):
    """Bubblewrap re-binds protected config read-only at spawn time."""
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir()
    cfg = cfg_dir / "config.toml"
    cfg.write_text("x\n", encoding="utf-8")
    proj = tmp_path / "proj"
    proj.mkdir()
    monkeypatch.setattr(
        isolation, "select_backend",
        lambda mode, **kw: SimpleNamespace(backend="bwrap"))
    monkeypatch.setattr(isolation.shutil, "which",
                        lambda name: "/usr/bin/bwrap" if name == "bwrap" else None)
    argv, detail = isolation.wrap_protect_config_argv(
        [sys.executable, "-m", "pedacito", "gui"],
        write_roots=[proj], protected_paths=(cfg_dir,),
        backend="bwrap", cwd=proj)
    assert argv[0] == "/usr/bin/bwrap"
    assert "read-only" in detail
    assert "--ro-bind" in argv
    # bwrap argv carries native str() paths; compare in portable posix form.
    assert cfg_dir.as_posix() in [Path(a).as_posix() for a in argv]
    # The target command follows the final "--" separator.
    sep = argv.index("--")
    assert argv[sep + 1:] == [sys.executable, "-m", "pedacito", "gui"]


def _q(value) -> str:
    """Mirror the production Scheme-string escaping used by
    ``isolation._seatbelt_protect_config_profile`` (``\\`` -> ``\\\\`` and
    ``"`` -> ``\\"``), so Windows path expectations match on every platform.
    """
    return str(value).replace("\\", "\\\\").replace('"', '\\"')


def test_seatbelt_protect_config_profile_denies_only_protected_writes(tmp_path):
    protected_dir = tmp_path / "config"
    protected_dir.mkdir()
    protected_file = protected_dir / "config.toml"
    protected_file.write_text("x\n", encoding="utf-8")
    roots = [tmp_path / "proj", tmp_path / "state"]
    roots[0].mkdir()
    roots[1].mkdir()
    profile = isolation._seatbelt_protect_config_profile(
        roots, [protected_dir, protected_file])
    assert "(version 1)" in profile
    assert "(allow default)" in profile          # reads + network stay open
    assert "(deny file-write*)" in profile        # default-deny writes
    # An existing protected dir is denied as a subpath; a file as a literal.
    assert f'(subpath "{_q(protected_dir)}")' in profile
    assert f'(literal "{_q(protected_file)}")' in profile
    for root in roots:
        assert f'(subpath "{_q(root)}")' in profile
    # A nonexistent protected path still gets a literal deny (fail closed).
    profile2 = isolation._seatbelt_protect_config_profile(
        roots, [tmp_path / "missing.toml"])
    assert f'(literal "{_q(tmp_path / "missing.toml")}")' in profile2


def test_process_group_spawn_kwargs_posix_and_nt(monkeypatch):
    if os.name == "posix":
        kwargs = isolation.process_group_spawn_kwargs()
        assert kwargs.get("start_new_session") is True
    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x0200,
                        raising=False)
    kwargs = isolation.process_group_spawn_kwargs()
    assert kwargs == {"creationflags": 0x0200}
    monkeypatch.setattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0,
                        raising=False)
    assert isolation.process_group_spawn_kwargs() == {}


def test_terminate_process_group_kills_child_group():
    if os.name != "posix":
        pytest.skip("POSIX process-group teardown")
    sleeper = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(120)"],
        start_new_session=True,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        rc = isolation.terminate_process_group(sleeper, timeout=10.0)
        assert rc is not None
        assert not _pid_alive(sleeper.pid)
    finally:
        if _pid_alive(sleeper.pid):
            sleeper.kill()
            sleeper.wait(timeout=5)


def test_terminate_process_group_windows_fallback_path(monkeypatch):
    """The os.name == 'nt' branch stays portable (terminate/kill, no killpg)."""
    if os.name != "posix":
        pytest.skip("real child on POSIX host")
    sleeper = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(120)"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        monkeypatch.setattr(os, "name", "nt")
        rc = isolation.terminate_process_group(sleeper, timeout=10.0)
        assert rc is not None
        assert not _pid_alive(sleeper.pid)
    finally:
        if _pid_alive(sleeper.pid):
            sleeper.kill()
            sleeper.wait(timeout=5)


def test_terminate_process_group_handles_none_and_dead_proc():
    assert isolation.terminate_process_group(None) is None
    dead = _FakeProc(pid=1, rc=3)
    assert isolation.terminate_process_group(dead) == 3


def test_windows_protect_config_fails_closed(monkeypatch, tmp_path):
    """win_restricted cannot deny writes: --protect-config refuses on Windows."""
    cfgdir = tmp_path / "config"
    cfgdir.mkdir()
    cfg = cfgdir / "config.toml"
    cfg.write_text('model = "builder"\n', encoding="utf-8")
    proj = tmp_path / "proj"
    proj.mkdir()
    monkeypatch.setattr(sys, "platform", "win32")
    caps = isolation.available_backends()
    assert "win_restricted" in caps
    assert caps["win_restricted"].native is False
    assert "cannot deny" in (caps["win_restricted"].unsupported_reason or "")
    with pytest.raises(isolation.IsolationUnsupportedError):
        isolation.select_backend(isolation.MODE_PROTECT_CONFIG)
    with pytest.raises(isolation.IsolationUnsupportedError):
        isolation.activate_protect_config(
            [cfgdir], apply_os=True, write_roots=[proj])
    # The split GUI shell is Windows-unsupported too (fail closed, no spawn).
    assert isolation.defer_protect_config_for_split_gui(
        SimpleNamespace(cmd="gui"), protect_config=True, env={},
        platform="win32") is False


_POSIX_ONLY_MODULES = frozenset({
    "fcntl", "resource", "pwd", "grp", "termios", "pty", "posix", "spwd",
    "nis", "_posixsubprocess",
})

_LINUX_ONLY_RELATIVE = frozenset({"sandbox_linux"})


def test_split_helpers_have_no_posix_only_top_level_imports():
    """Windows portability: POSIX-only modules are lazy, never top-level."""
    files = [ROOT / "pedacito" / "isolation.py",
             ROOT / "pedacito" / "gui" / "desktop.py",
             ROOT / "pedacito" / "gui" / "server.py"]
    for path in files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in tree.body:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root_mod = alias.name.split(".")[0]
                    assert root_mod not in _POSIX_ONLY_MODULES, (
                        f"{path.name}: top-level import {alias.name}")
                    assert root_mod not in _LINUX_ONLY_RELATIVE, (
                        f"{path.name}: top-level import {alias.name}")
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                root_mod = (node.module or "").split(".")[0]
                assert root_mod not in _POSIX_ONLY_MODULES, (
                    f"{path.name}: top-level from-import {node.module}")
            elif isinstance(node, ast.ImportFrom):
                # Relative imports (from . import X) of Linux-only modules.
                for alias in node.names:
                    assert alias.name not in _LINUX_ONLY_RELATIVE, (
                        f"{path.name}: top-level relative import {alias.name}")
        # Textual guard: every occurrence of a Linux/POSIX-only import sits
        # inside a function/class body (indented), never at module level.
        text = path.read_text(encoding="utf-8")
        for pattern in (r"\bimport fcntl\b", r"\bimport resource\b",
                        r"\bimport sandbox_linux\b",
                        r"from \. import sandbox_linux\b"):
            for match in re.finditer(pattern, text):
                line_start = text.rfind("\n", 0, match.start()) + 1
                indent = len(text[line_start:match.start()])
                line_no = text.count("\n", 0, match.start()) + 1
                assert indent > 0, (
                    f"{path.name}:{line_no}: POSIX/Linux-only module imported "
                    "at module top level (breaks Windows/macOS import)")


def test_native_desktop_refusal_unchanged_for_confined_process(tmp_path):
    """Slice 8A contract: an ALREADY-confined in-process protect-config state
    still refuses the native desktop (QtWebEngine SIGTRAP under Landlock)."""
    cfgdir = tmp_path / "config"
    cfgdir.mkdir()
    assert desktop_mod.protect_config_native_desktop_refusal() == ""
    isolation.configure_protect_config([cfgdir])
    try:
        refusal = desktop_mod.protect_config_native_desktop_refusal()
        assert refusal
        assert "protect-config" in refusal
        assert "SIGTRAP" in refusal
        assert "browser" in refusal.lower()
        launched = desktop_mod.launch_desktop(object(), "http://127.0.0.1:1234/")
        assert launched["tier"] == 2
        assert launched["native"] is False
        assert launched["blocking"] is False
        assert "protect-config" in str(launched.get("reason") or "")
        assert desktop_mod.launch(object(), "http://127.0.0.1:1234/") == "failed"
        assert "protect-config" in desktop_mod.last_launch_error()
        explicit = desktop_mod.launch_desktop(
            object(), "http://127.0.0.1:1234/", browser_only=True)
        assert explicit["tier"] == 2
        assert explicit["reason"] == "explicit --browser"
    finally:
        isolation.reset_protect_config()
    # Reset: the refusal lifts and the native shell is allowed again.
    assert desktop_mod.protect_config_native_desktop_refusal() == ""


# --------------------------------------------------------------------------- #
# B) kernel-denied writes to the protected config
# --------------------------------------------------------------------------- #

def test_inprocess_fileio_write_blocked_without_owner_context(tmp_path):
    cfgdir = tmp_path / "config"
    cfgdir.mkdir()
    cfg = cfgdir / "config.toml"
    original = b'model = "builder"\n'
    cfg.write_bytes(original)
    isolation.configure_protect_config([cfgdir])
    try:
        # Unauthorized in-process write: fail closed, bytes untouched.
        with pytest.raises(isolation.ProtectedConfigError):
            fileio.write_bytes(cfg, b"agent-hack\n")
        assert cfg.read_bytes() == original
        with pytest.raises(isolation.ProtectedConfigError):
            isolation.guard_config_write(cfg)
        assert isolation.protected_write_refusal(cfg)
        # Authorized owner context (no OS broker in-process): direct write.
        with isolation.owner_config_change():
            fileio.write_bytes(cfg, b"owner-updated\n")
        assert cfg.read_bytes() == b"owner-updated\n"
        # Still denied once the owner context leaves.
        with pytest.raises(isolation.ProtectedConfigError):
            fileio.write_bytes(cfg, b"agent-hack-2\n")
        assert cfg.read_bytes() == b"owner-updated\n"
    finally:
        isolation.reset_protect_config()


_LANDLOCK_PROBE = r'''
import json, os, subprocess, sys, tempfile
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from pedacito import fileio, isolation

cfg = Path(sys.argv[2])
proj = Path(sys.argv[3])
original = cfg.read_bytes()
info = isolation.activate_protect_config(
    [cfg.parent], apply_os=True, write_roots=[proj])
out = {"os_enforced": bool(info.get("os_enforced")),
       "backend": info.get("backend")}
# 1) In-process unauthorized write: kernel/guard denied, bytes unchanged.
try:
    fileio.write_bytes(cfg, b"agent\n")
    out["direct_write"] = "FAIL"
except isolation.ProtectedConfigError:
    out["direct_write"] = "ProtectedConfigError"
except PermissionError:
    out["direct_write"] = "PermissionError"
# 2) Authorized owner write through the out-of-sandbox broker succeeds.
with isolation.owner_config_change():
    fileio.write_bytes(cfg, b"owner\n")
out["owner_write_ok"] = cfg.read_bytes() == b"owner\n"
# 3) A child process (agent/subprocess stand-in) inherits the boundary and is
#    kernel-denied on the protected file.
child = r"""
import pathlib, sys
p = pathlib.Path(sys.argv[1])
try:
    p.write_text("child-hack")
    print("WROTE")
except PermissionError as exc:
    print("DENIED", "PermissionError", exc.errno)
except Exception as exc:
    print("DENIED", type(exc).__name__, getattr(exc, "errno", ""))
"""
proc = subprocess.run([sys.executable, "-c", child, str(cfg)],
                      capture_output=True, text=True, encoding="utf-8",
                      errors="replace", timeout=30)
out["child_out"] = proc.stdout.strip()
out["cfg_unchanged_after_denied_write"] = cfg.read_bytes() == b"owner\n"
# 4) Reads of the protected config stay allowed for the confined process.
out["read_ok"] = cfg.read_bytes() == b"owner\n"
isolation.reset_isolation_state(cleanup=False)
out["original"] = original.decode("utf-8", "replace")
print("RESULT=" + json.dumps(out))
'''


@requires_landlock
def test_landlock_denies_agent_writes_and_owner_broker_persists(tmp_path):
    """OS-enforced protect-config: agent writes kernel-denied (EACCES),
    owner broker writes still persist (Slice 1B contract B)."""
    home = tmp_path / "home"
    cfgdir = home / ".config" / "pedacito"
    cfgdir.mkdir(parents=True)
    cfg = cfgdir / "config.toml"
    cfg.write_text('model = "builder"\n', encoding="utf-8")
    proj = tmp_path / "proj"
    proj.mkdir()
    env = _isolated_env(tmp_path)
    done = subprocess.run(
        [sys.executable, "-c", _LANDLOCK_PROBE, str(ROOT), str(cfg), str(proj)],
        env=env, cwd=str(ROOT), capture_output=True, text=True,
        encoding="utf-8", timeout=60)
    assert done.returncode == 0, done.stderr[-2000:]
    line = [ln for ln in done.stdout.splitlines()
            if ln.startswith("RESULT=")][-1]
    out = json.loads(line.split("=", 1)[1])
    assert out["os_enforced"] is True
    assert out["backend"] == "landlock"
    assert out["direct_write"] in ("ProtectedConfigError", "PermissionError")
    assert out["owner_write_ok"] is True
    assert "WROTE" not in out["child_out"]
    assert "DENIED" in out["child_out"]
    assert "PermissionError" in out["child_out"]
    assert out["cfg_unchanged_after_denied_write"] is True
    assert out["read_ok"] is True
    # The original config content is gone only because the OWNER wrote it.
    assert out["original"] == 'model = "builder"\n'
    # Final on-disk state: exactly the owner-written bytes.
    assert cfg.read_bytes() == b"owner\n"


# --------------------------------------------------------------------------- #
# C) owner endpoints under a confined backend
# --------------------------------------------------------------------------- #

_CONFINED_GUI_PROBE = r'''
import json, sys, threading
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from pedacito import isolation
from pedacito.gui import core as gui_core
from pedacito.gui import server as gui_server

proj = Path(sys.argv[2])
info = isolation.activate_protect_config(
    [Path(sys.argv[3])], apply_os=True, write_roots=[proj])
gui_core.STATE.set_root(str(proj))
srv = gui_server.create_server(0)
thread = threading.Thread(target=srv.serve_forever, daemon=True)
thread.start()
print("OS_ENFORCED=" + ("1" if info.get("os_enforced") else "0"), flush=True)
print("PORT=" + str(srv.server_address[1]), flush=True)
try:
    sys.stdin.read()
except Exception:
    pass
try:
    srv.shutdown()
except Exception:
    pass
isolation.reset_isolation_state(cleanup=False)
print("BYE", flush=True)
'''


@requires_landlock
def test_confined_backend_owner_endpoints_and_denied_writes(tmp_path):
    """Settings/ack/external-roots answer promptly under Landlock confinement;
    owner persists config.toml while subprocess writes stay kernel-denied."""
    home = tmp_path / "home"
    cfgdir = home / ".config" / "pedacito"
    cfgdir.mkdir(parents=True)
    cfg = cfgdir / "config.toml"
    original = b'model = "builder"\n'
    cfg.write_bytes(original)
    proj = tmp_path / "proj"
    proj.mkdir()
    ext = tmp_path / "ext"
    ext.mkdir()
    env = _isolated_env(tmp_path)
    proc = subprocess.Popen(
        [sys.executable, "-c", _CONFINED_GUI_PROBE, str(ROOT), str(proj),
         str(cfgdir)],
        env=env, cwd=str(proj), stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        encoding="utf-8", errors="replace")
    try:
        # Wait for the confined backend to print its bound port.
        port = None
        deadline = time.monotonic() + 60.0
        lines: list[str] = []
        while time.monotonic() < deadline and port is None:
            line = proc.stdout.readline()
            if not line:
                break
            lines.append(line)
            if line.startswith("PORT="):
                port = int(line.split("=", 1)[1].strip())
        assert port is not None, "".join(lines) + (proc.stderr.read() or "")
        base = f"http://127.0.0.1:{port}"

        # 1) GET /api/settings: ok + schema, promptly (never hangs).
        started = time.monotonic()
        status, payload = _http("GET", base + "/api/settings", timeout=20.0)
        elapsed = time.monotonic() - started
        assert status == 200, payload
        assert payload.get("ok") is not False
        assert isinstance(payload.get("schema"), list) and payload["schema"]
        assert elapsed < 10.0, f"settings payload took {elapsed:.1f}s"

        # 2) POST /api/security/ack: ok + .pedacito/security_ack.json landed.
        status, payload = _http(
            "POST", base + "/api/security/ack",
            body={"fingerprints": [FP64]}, timeout=20.0)
        assert status == 200, payload
        assert payload.get("ok") is True
        assert FP64 in (payload.get("acknowledged") or [])
        ack_file = proj / ".pedacito" / "security_ack.json"
        assert ack_file.is_file(), "security_ack.json was not persisted"
        assert FP64 in ack_file.read_text(encoding="utf-8")

        # 3) External roots: add persists through the OWNER broker under
        #    Landlock; subprocess writes remain denied; revoke removes it.
        status, payload = _http(
            "POST", base + "/api/external/roots",
            body={"action": "add", "kind": "read", "value": str(ext)},
            timeout=20.0)
        assert status == 200, payload
        assert payload.get("ok") is True
        assert ext.as_posix() in (payload.get("allowed_read_roots") or [])
        cfg_text = cfg.read_text(encoding="utf-8")
        assert "allowed_read_roots" in cfg_text and ext.as_posix() in cfg_text

        # Permission/validation errors answer with explicit non-ok detail.
        status, payload = _http(
            "POST", base + "/api/external/roots",
            body={"action": "add", "kind": "read", "value": "relative/dir"},
            timeout=20.0)
        assert status == 400
        assert payload.get("ok") is False
        assert payload.get("detail")
        status, payload = _http(
            "POST", base + "/api/external/roots",
            body={"action": "bogus"}, timeout=20.0)
        assert status == 400
        assert payload.get("ok") is False and payload.get("detail")

        # 4) Agent/subprocess write from the confined backend: kernel-denied.
        probe = (
            "import pathlib, sys\n"
            f"p = pathlib.Path({str(cfg)!r})\n"
            "try:\n"
            "    p.write_text('agent-hack')\n"
            "    print('WROTE')\n"
            "except PermissionError as exc:\n"
            "    print('DENIED PermissionError', exc.errno)\n"
            "except Exception as exc:\n"
            "    print('DENIED', type(exc).__name__)\n"
        )
        snapshot = cfg.read_bytes()
        status, payload = _http(
            "POST", base + "/api/runner/exec",
            body={"command": [sys.executable, "-c", probe], "timeout": 25},
            timeout=40.0)
        assert status == 200, payload
        stdout = str(payload.get("stdout") or "")
        assert "WROTE" not in stdout, payload
        assert "DENIED" in stdout or payload.get("exit_code") not in (0, None), \
            payload
        assert "PermissionError" in stdout or "ProtectedConfigError" in \
            str(payload.get("traceback_summary") or "") + stdout, payload
        assert cfg.read_bytes() == snapshot

        # 5) Revoke through the owner path.
        status, payload = _http(
            "POST", base + "/api/external/roots",
            body={"action": "revoke", "kind": "read", "value": str(ext)},
            timeout=20.0)
        assert status == 200, payload
        assert payload.get("ok") is True
        assert ext.as_posix() not in (payload.get("allowed_read_roots") or [])
        assert ext.as_posix() not in cfg.read_text(encoding="utf-8")
    finally:
        try:
            if proc.stdin:
                proc.stdin.close()
        except Exception:
            pass
        try:
            proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)


def _run_owner_endpoint_suite(base: str, cfg: Path, proj: Path,
                              ext: Path) -> None:
    """Shared owner-endpoint + denied-write assertions for a live backend."""
    started = time.monotonic()
    status, payload = _http("GET", base + "/api/settings", timeout=20.0)
    elapsed = time.monotonic() - started
    assert status == 200, payload
    assert payload.get("ok") is not False
    assert isinstance(payload.get("schema"), list) and payload["schema"]
    assert elapsed < 10.0, f"settings payload took {elapsed:.1f}s"

    status, payload = _http("POST", base + "/api/security/ack",
                            body={"fingerprints": [FP64]}, timeout=20.0)
    assert status == 200, payload
    assert payload.get("ok") is True
    ack_file = proj / ".pedacito" / "security_ack.json"
    assert ack_file.is_file()
    assert FP64 in ack_file.read_text(encoding="utf-8")

    status, payload = _http("POST", base + "/api/external/roots",
                            body={"action": "add", "kind": "read",
                                  "value": str(ext)}, timeout=20.0)
    assert status == 200, payload
    assert payload.get("ok") is True
    assert ext.as_posix() in (payload.get("allowed_read_roots") or [])
    cfg_text = cfg.read_text(encoding="utf-8")
    assert "allowed_read_roots" in cfg_text and ext.as_posix() in cfg_text

    status, payload = _http("POST", base + "/api/external/roots",
                            body={"action": "add", "kind": "read",
                                  "value": "relative/dir"}, timeout=20.0)
    assert status == 400 and payload.get("ok") is False and payload.get("detail")

    probe = (
        "import pathlib, sys\n"
        f"p = pathlib.Path({str(cfg)!r})\n"
        "try:\n"
        "    p.write_text('agent-hack')\n"
        "    print('WROTE')\n"
        "except PermissionError as exc:\n"
        "    print('DENIED PermissionError', exc.errno)\n"
        "except Exception as exc:\n"
        "    print('DENIED', type(exc).__name__)\n"
    )
    snapshot = cfg.read_bytes()
    status, payload = _http("POST", base + "/api/runner/exec",
                            body={"command": [sys.executable, "-c", probe],
                                  "timeout": 25}, timeout=40.0)
    assert status == 200, payload
    stdout = str(payload.get("stdout") or "")
    assert "WROTE" not in stdout, payload
    assert "DENIED" in stdout or payload.get("exit_code") not in (0, None), \
        payload
    assert cfg.read_bytes() == snapshot

    status, payload = _http("POST", base + "/api/external/roots",
                            body={"action": "revoke", "kind": "read",
                                  "value": str(ext)}, timeout=20.0)
    assert status == 200, payload
    assert payload.get("ok") is True
    assert ext.as_posix() not in cfg.read_text(encoding="utf-8")


@requires_landlock
@requires_procfs
def test_cli_split_backend_confinement_endpoints_and_sigint(tmp_path):
    """Real CLI split (tier-2 parent, deterministic): confined backend child,
    owner endpoints, kernel-denied agent writes, clean Ctrl-C teardown."""
    from pedacito import instances as instances_mod
    instances_dir = tmp_path / "instances"
    instances_mod.create_instance(INSTANCE_NAME,
                                  instances_dir=str(instances_dir))
    cfg = instances_dir / INSTANCE_NAME / "config" / "config.toml"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    # A fresh instance has no config.toml yet; the owner
    # settings path requires one to exist (fail-closed).
    if not cfg.exists():
        cfg.write_text('model = "builder"\n', encoding="utf-8")
    proj = tmp_path / "proj"
    proj.mkdir()
    ext = tmp_path / "ext"
    ext.mkdir()

    proc = _launch_split_cli(tmp_path, proj=proj, browser_only=True,
                             qt_offscreen=False)
    try:
        url = _wait_split_url(tmp_path, proc)
        base = url.rstrip("/")
        # The parent is UNCONFINED: it must not fall into the confined-process
        # native-desktop refusal path.
        parent_log = (tmp_path / "parent.log").read_text(
            encoding="utf-8", errors="replace")
        assert "native desktop window unavailable under Landlock" \
            not in parent_log

        children = _find_backend_children(proc.pid)
        assert len(children) == 1, children
        child = children[0]
        assert child["gui_backend"] == "1"
        assert child["protect_config"] == "1"
        assert child["wrapped"] is None  # Landlock: in-process, no wrapper
        assert child["instance"] == INSTANCE_NAME
        # Landlock applies PR_SET_NO_NEW_PRIVS in the child.
        assert child["no_new_privs"] == "1"
        # Chromium sandbox intact: zero --no-sandbox anywhere.
        assert "--no-sandbox" not in child["cmdline"]
        assert "--no-sandbox" not in child["chromium_flags"]
        with open(f"/proc/{proc.pid}/cmdline", "rb") as fh:
            parent_cmd = fh.read().decode("utf-8", "replace")
        assert "--no-sandbox" not in parent_cmd

        _run_owner_endpoint_suite(base, cfg, proj, ext)

        # Ctrl-C: the parent terminates the backend group and exits cleanly.
        os.kill(proc.pid, signal.SIGINT)
        deadline = time.monotonic() + 25.0
        while proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.1)
        assert proc.poll() is not None, \
            "split parent did not exit on SIGINT within 25s"
        assert proc.returncode in (0, 130, -2, 128 + 2), proc.returncode
        assert not _wait_for(lambda: _pid_alive(child["pid"]), 10.0), \
            f"backend child {child['pid']} survived parent SIGINT"
    finally:
        if proc.poll() is None:
            _kill_tree(proc)


@requires_landlock
@requires_procfs
def test_cli_split_backend_shutdown_terminates_parent(tmp_path):
    """Backend shutdown: the parent notices the dead child, tears down and
    exits (no hang, no SIGTRAP)."""
    from pedacito import instances as instances_mod
    instances_dir = tmp_path / "instances"
    instances_mod.create_instance(INSTANCE_NAME,
                                  instances_dir=str(instances_dir))
    cfg = instances_dir / INSTANCE_NAME / "config" / "config.toml"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    # A fresh instance has no config.toml yet; the owner
    # settings path requires one to exist (fail-closed).
    if not cfg.exists():
        cfg.write_text('model = "builder"\n', encoding="utf-8")
    proj = tmp_path / "proj"
    proj.mkdir()
    proc = _launch_split_cli(tmp_path, proj=proj, browser_only=True,
                             qt_offscreen=False)
    try:
        url = _wait_split_url(tmp_path, proc)
        # Warm the backend so the page is fully loaded before shutdown.
        _wait_for(lambda: _http("GET", url.rstrip("/") + "/api/settings",
                                timeout=5.0)[0] == 200, 30.0, 0.5)
        time.sleep(3.0)
        children = _find_backend_children(proc.pid)
        assert children, "backend child not found"
        child_pid = children[0]["pid"]
        os.kill(child_pid, signal.SIGTERM)
        deadline = time.monotonic() + 30.0
        while proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.1)
        assert proc.poll() is not None, \
            "split parent hung after backend shutdown"
        assert proc.returncode != -5, "parent died by SIGTRAP"
        assert not _wait_for(lambda: _pid_alive(child_pid), 10.0)
        parent_log = (tmp_path / "parent.log").read_text(
            encoding="utf-8", errors="replace")
        assert "backend exited" in parent_log
    finally:
        if proc.poll() is None:
            _kill_tree(proc)


@requires_landlock
@requires_pyside6
@requires_procfs
def test_cli_split_native_shell_launches_and_exits_via_api(tmp_path):
    """Real Tier-1 native PySide6 shell (offscreen) over the confined backend:
    launches with zero SIGTRAP, serves owner endpoints, and the Exit-button
    path (/api/shutdown) closes parent + child cleanly."""
    if not _pyside6_importable_in_child_env(tmp_path):
        pytest.skip("PySide6 not importable in the isolated child environment")
    from pedacito import instances as instances_mod
    instances_dir = tmp_path / "instances"
    instances_mod.create_instance(INSTANCE_NAME,
                                  instances_dir=str(instances_dir))
    cfg = instances_dir / INSTANCE_NAME / "config" / "config.toml"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    # A fresh instance has no config.toml yet; the owner
    # settings path requires one to exist (fail-closed).
    if not cfg.exists():
        cfg.write_text('model = "builder"\n', encoding="utf-8")
    proj = tmp_path / "proj"
    proj.mkdir()
    ext = tmp_path / "ext"
    ext.mkdir()

    proc = _launch_split_cli(tmp_path, proj=proj, browser_only=False,
                             qt_offscreen=True)
    try:
        url = _wait_split_url(tmp_path, proc)
        base = url.rstrip("/")
        parent_log = (tmp_path / "parent.log").read_text(
            encoding="utf-8", errors="replace")
        # Tier-1: the native shell must NOT fall back to the browser notice.
        assert "Desktop shell unavailable" not in parent_log, parent_log[-2000:]
        assert "SIGTRAP" not in parent_log
        children = _find_backend_children(proc.pid)
        assert len(children) == 1, children
        child = children[0]
        assert child["gui_backend"] == "1" and child["protect_config"] == "1"
        assert child["no_new_privs"] == "1"
        assert "--no-sandbox" not in child["cmdline"]
        assert "--no-sandbox" not in child["chromium_flags"]

        _run_owner_endpoint_suite(base, cfg, proj, ext)

        # Exit-button path: /api/shutdown closes the whole desktop app.
        status, payload = _http("POST", base + "/api/shutdown", body={},
                                timeout=15.0)
        assert status == 200 and payload.get("ok") is True, payload
        deadline = time.monotonic() + 40.0
        while proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.1)
        assert proc.poll() is not None, "parent hung after /api/shutdown"
        assert proc.returncode == 0, proc.returncode
        assert not _wait_for(lambda: _pid_alive(child["pid"]), 10.0), \
            "backend child survived the Exit-button shutdown"
    finally:
        if proc.poll() is None:
            _kill_tree(proc)


@requires_landlock
@requires_pyside6
@requires_procfs
def test_cli_split_native_shell_sigint_cleanup(tmp_path):
    """Ctrl-C on the Tier-1 native shell must clean up the backend child."""
    if not _pyside6_importable_in_child_env(tmp_path):
        pytest.skip("PySide6 not importable in the isolated child environment")
    from pedacito import instances as instances_mod
    instances_dir = tmp_path / "instances"
    instances_mod.create_instance(INSTANCE_NAME,
                                  instances_dir=str(instances_dir))
    cfg = instances_dir / INSTANCE_NAME / "config" / "config.toml"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    # A fresh instance has no config.toml yet; the owner
    # settings path requires one to exist (fail-closed).
    if not cfg.exists():
        cfg.write_text('model = "builder"\n', encoding="utf-8")
    proj = tmp_path / "proj"
    proj.mkdir()
    proc = _launch_split_cli(tmp_path, proj=proj, browser_only=False,
                             qt_offscreen=True)
    try:
        url = _wait_split_url(tmp_path, proc)
        _wait_for(lambda: _http("GET", url.rstrip("/") + "/api/settings",
                                timeout=5.0)[0] == 200, 30.0, 0.5)
        time.sleep(3.0)
        children = _find_backend_children(proc.pid)
        assert children
        child_pid = children[0]["pid"]
        os.kill(proc.pid, signal.SIGINT)
        deadline = time.monotonic() + 25.0
        while proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.1)
        assert proc.poll() is not None, \
            "Tier-1 parent hung on SIGINT (idle Qt event loop)"
        assert proc.returncode != -5
        assert not _wait_for(lambda: _pid_alive(child_pid), 10.0), \
            "backend child survived SIGINT"
    finally:
        if proc.poll() is None:
            _kill_tree(proc)


# --------------------------------------------------------------------------- #
# C) real desktop_cdp.py native check (skip cleanly without a usable stack)
# --------------------------------------------------------------------------- #

@requires_landlock
@requires_pyside6
@requires_procfs
def test_desktop_cdp_native_split_launch_and_exit(tmp_path):
    """scripts/dogfood/desktop_cdp.py drives the REAL native split shell:
    first paint over the confined backend, Exit-button click, clean process
    exit with the backend child terminated."""
    if not _pyside6_importable_in_child_env(tmp_path):
        pytest.skip("PySide6 not importable in the isolated child environment")
    from pedacito import instances as instances_mod
    cdp_name = "wp91000cdp"
    instances_dir = tmp_path / "instances"
    instances_mod.create_instance(cdp_name, instances_dir=str(instances_dir))
    cfg = instances_dir / cdp_name / "config" / "config.toml"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    # A fresh instance has no config.toml yet; the owner
    # settings path requires one to exist (fail-closed).
    if not cfg.exists():
        cfg.write_text('model = "builder"\n', encoding="utf-8")
    proj = tmp_path / "proj"
    proj.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    env = _isolated_env(tmp_path, instances_dir=instances_dir,
                        qt_offscreen=True)
    shim = tmp_path / "pdc-split.sh"
    shim.write_text(
        "#!/bin/sh\n"
        f"export HOME='{home}'\n"
        f"export XDG_CONFIG_HOME='{home / '.config'}'\n"
        f"export XDG_STATE_HOME='{home / '.local' / 'state'}'\n"
        f"export XDG_CACHE_HOME='{home / '.cache'}'\n"
        f"export XDG_DATA_HOME='{home / '.local' / 'share'}'\n"
        f"export PEDACITO_INSTANCES_DIR='{instances_dir}'\n"
        f"export PYTHONPATH='{_child_pythonpath()}'\n"
        "export QT_QPA_PLATFORM=offscreen\n"
        "export PEDACITO_CHECK_FOR_UPDATES=0\n"
        f"exec {sys.executable} -m pedacito --instance {cdp_name} "
        "--protect-config \"$@\"\n",
        encoding="utf-8")
    shim.chmod(0o755)
    cdp_port = _free_port()
    driver = ROOT / "scripts" / "dogfood" / "desktop_cdp.py"
    launch_env = dict(os.environ)
    launch_env.update(env)
    launch = subprocess.run(
        [sys.executable, str(driver), "launch", "--pdc", str(shim),
         "--cdp-port", str(cdp_port), "--gui-port", "0",
         "--project", str(proj),
         "--xdg-config", str(home / ".config"),
         "--log", str(tmp_path / "cdp.log"), "--timeout", "90"],
        env=launch_env, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=150)
    if launch.returncode != 0:
        tail = (tmp_path / "cdp.log").read_text(
            encoding="utf-8", errors="replace")[-1500:]
        reason = launch.stdout.strip()[-800:] or tail.strip()[-400:]
        if "first-paint" in reason or "blank" in reason.lower():
            pytest.skip("offscreen rendering unavailable for CDP first paint: "
                        f"{reason[:300]}")
        pytest.fail(f"desktop_cdp launch failed: {reason}\nlog tail:\n{tail}")
    launch_info = json.loads(launch.stdout)
    assert launch_info.get("ok") is True, launch_info
    parent_pid = int(launch_info["pid"])
    try:
        # The confined backend child is alive under the native shell.
        children = _find_backend_children(parent_pid)
        assert children, "no confined backend child under the native shell"
        assert children[0]["gui_backend"] == "1"
        assert children[0]["no_new_privs"] == "1"
        # Exit journey: click Exit, confirm "Stop server", verify clean exit.
        for _ in range(3):
            subprocess.run(
                [sys.executable, str(driver), "click",
                 "--cdp-port", str(cdp_port), "--selector", "#exitBtn"],
                env=launch_env, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=60)
            time.sleep(1.0)
            confirm = subprocess.run(
                [sys.executable, str(driver), "click",
                 "--cdp-port", str(cdp_port), "--text", "Stop server"],
                env=launch_env, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=60)
            if confirm.returncode == 0:
                break
            time.sleep(0.5)
        check = subprocess.run(
            [sys.executable, str(driver), "check-exit",
             "--pid", str(parent_pid), "--timeout", "40"],
            env=launch_env, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=90)
        check_info = json.loads(check.stdout)
        assert check_info.get("ok") is True, check_info
        assert not check_info.get("killed_after_hang")
        # No orphaned confined backend for this instance.
        deadline = time.monotonic() + 10.0
        orphan = True
        while time.monotonic() < deadline:
            orphan = False
            for entry in _proc_entries():
                try:
                    environ = (entry / "environ").read_bytes().decode(
                        "utf-8", "replace")
                except OSError:
                    continue
                if (f"PEDACITO_INSTANCE={cdp_name}" in environ
                        and isolation.ENV_GUI_BACKEND + "=1" in environ):
                    orphan = True
                    break
            if not orphan:
                break
            time.sleep(0.25)
        assert not orphan, "confined backend child orphaned after Exit"
    finally:
        if _pid_alive(parent_pid):
            try:
                os.kill(parent_pid, signal.SIGTERM)
            except OSError:
                pass
            _wait_for(lambda: not _pid_alive(parent_pid), 15.0)
            if _pid_alive(parent_pid):
                try:
                    os.killpg(os.getpgid(parent_pid), signal.SIGKILL)
                except OSError:
                    pass


# --------------------------------------------------------------------------- #
# C) static frontend assertions (Slice 1B-B landed)
# --------------------------------------------------------------------------- #

_STATIC = ROOT / "pedacito" / "gui" / "static"


def test_security_js_surfaces_ok_false_details_with_busy_states():
    text = (_STATIC / "views" / "security.js").read_text(encoding="utf-8")
    # Every ack/gitignore/roots handler checks j.ok and toasts j.detail.
    assert text.count("j.ok === false") >= 3
    assert "PDC.toast((j && j.detail" in text
    assert "Could not acknowledge that finding." in text
    assert "Could not acknowledge findings." in text
    # External roots: failed loads surface an error + Retry, not a dead click.
    assert "setLoadErr" in text
    assert "common.retry" in text
    assert "Could not load external roots." in text
    # Busy state disables action buttons while a request is in flight.
    assert "disabled=${!!busy}" in text


def test_settings_js_fetch_always_settles_with_error_box_and_retry():
    text = (_STATIC / "settings.js").read_text(encoding="utf-8")
    # The load promise ALWAYS settles: timeout rejects, finish() clears timer.
    assert "settings.load_timeout" in text
    assert "finish(reject" in text
    assert "clearTimeout(timer)" in text
    # Error box + Retry button; never a forever-"Loading..." modal.
    assert "settingsLoadError" in text
    assert "settingsRetryBtn" in text
    assert "note-box err" in text
    # openSettings is wrapped so any failure shows a visible error modal.
    assert "settingsOpenError" in text
    assert "openSettingsInner" in text


def test_dialogs_js_prunes_disconnected_modal_overlays():
    text = (_STATIC / "views" / "dialogs.js").read_text(encoding="utf-8")
    # A stale overlay left in modalStack keeps shell.inert true forever (every
    # click looks dead); syncModalChrome must prune disconnected entries.
    assert "isConnected" in text
    assert "modalStack" in text


def test_service_worker_version_matches_package():
    sw = (_STATIC / "sw.js").read_text(encoding="utf-8")
    match = re.search(r"PED_VERSION\s*=\s*'([^']+)'", sw)
    assert match, "sw.js PED_VERSION missing"
    import pedacito
    assert match.group(1) == pedacito.__version__