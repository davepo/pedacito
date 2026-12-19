"""WP-9002 (ARCH-06): cross-platform OS sandbox hardening.

Deterministic, mocked tests that run on every platform:

* Linux Landlock `read-only` grants write ONLY to a private temp dir (never the
  shared host `/tmp`), repoints `TMPDIR`/`TMP`/`TEMP` at it, and cleans it up
  via a fork so the parent can remove it;
* `bwrap` + Landlock TCP/UDP honesty: the loopback-port notice discloses the
  non-loopback TCP + UDP exposure, and `read-only` runs never drop
  `--unshare-net`;
* `bwrap` never creates stub guarded files on the host, and a workspace-write
  command's planted guard rails are reaped after the run;
* `SECRET_DIRS` covers the OS keychain directories and `_probe_cache` is
  lock-protected and keyed by cwd;
* Windows: >4KB stdin is fed on a helper thread AFTER `ResumeThread`, the
  `_LABELED_CACHE` is keyed by file identity, Low-Integrity labels are tracked
  and restored without a cap, GUARDED covers `pedacito.toml`/`.pedacitoignore`,
  the Job Object gets UI restrictions, and the wait loop polls the session
  `cancel_event`.
"""

from __future__ import annotations

import glob
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import types
from ctypes import wintypes
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import proc, sandbox, sandbox_linux, sandbox_win  # noqa: E402
from pedacito import session_ctx  # noqa: E402
from pedacito.config import Config  # noqa: E402


# --------------------------------------------------------------------------- #
# 1. Landlock read-only: private temp dir, never host /tmp                    #
# --------------------------------------------------------------------------- #

def _mock_landlock(monkeypatch, granted):
    monkeypatch.setattr(sandbox_linux, "landlock_abi_version", lambda: 4)
    monkeypatch.setattr(sandbox_linux, "_prctl", lambda: 0)
    monkeypatch.setattr(sandbox_linux, "_create_ruleset", lambda *a: 7)
    monkeypatch.setattr(sandbox_linux, "_add_path_rule",
                        lambda fd, p, acc: granted.append(p) or 0)
    monkeypatch.setattr(sandbox_linux, "_restrict_self", lambda fd: 0)
    monkeypatch.setattr(sandbox_linux.os, "close", lambda fd: None)


def test_apply_landlock_read_only_uses_private_tmp_not_host_tmp(monkeypatch,
                                                                tmp_path):
    host_tmp = str(Path(tempfile.gettempdir()).resolve())
    granted = []
    _mock_landlock(monkeypatch, granted)
    monkeypatch.setattr(sandbox_linux.os, "environ", dict(os.environ))
    private = tmp_path / "private-tmp"
    private.mkdir()

    sandbox_linux.apply_landlock(
        Path("/proj"), "read-only", [], False, (), private_tmp=private)

    resolved = str(private.resolve())
    assert resolved in granted
    assert host_tmp not in granted
    assert sandbox_linux.os.environ["TMPDIR"] == resolved
    assert sandbox_linux.os.environ["TMP"] == resolved
    assert sandbox_linux.os.environ["TEMP"] == resolved


def test_apply_landlock_workspace_write_still_grants_host_tmp(monkeypatch):
    host_tmp = str(Path(tempfile.gettempdir()).resolve())
    granted = []
    _mock_landlock(monkeypatch, granted)
    sandbox_linux.apply_landlock(Path("/proj"), "workspace-write", [], False, ())
    assert host_tmp in granted


def test_private_tmp_path_explicit_and_fresh(tmp_path):
    explicit = tmp_path / "explicit"
    explicit.mkdir()
    assert sandbox_linux._private_tmp_path(explicit) == explicit.resolve()
    fresh = sandbox_linux._private_tmp_path(None)
    try:
        assert fresh.is_dir()
        assert fresh != Path(tempfile.gettempdir()).resolve()
    finally:
        shutil.rmtree(fresh, ignore_errors=True)


def test_build_wrapper_argv_private_tmp():
    argv = sandbox_linux.build_wrapper_argv(
        ["echo"], root=Path("/proj"), mode="read-only", extra_rw=[],
        guarded=(), network=False, private_tmp="/tmp/pvt")
    i = argv.index("--private-tmp")
    assert argv[i + 1] == "/tmp/pvt"


def test_parse_argv_private_tmp():
    parsed = sandbox_linux._parse_argv(
        ["--mode", "read-only", "--root", "/proj", "--private-tmp", "/tmp/pvt",
         "--", "echo", "hi"])
    assert parsed.private_tmp == "/tmp/pvt"


def _read_only_parsed(root="/proj"):
    return sandbox_linux._Parsed(
        "read-only", root, [], [], False, ["true"], [], False, None)


def test_main_parent_forks_and_cleans_up_private_tmp(monkeypatch, tmp_path):
    parsed = _read_only_parsed(str(tmp_path / "proj"))
    monkeypatch.setattr(sandbox_linux, "_parse_argv", lambda a: parsed)
    monkeypatch.setattr(sandbox_linux.tempfile, "mkdtemp",
                        lambda *a, **k: str(tmp_path / "pvt"))
    monkeypatch.setattr(sandbox_linux.os, "fork", lambda: 12345, raising=False)
    events = []
    monkeypatch.setattr(sandbox_linux.os, "waitpid",
                        lambda pid, opts: events.append("waitpid") or (pid, 0),
                        raising=False)
    monkeypatch.setattr(sandbox_linux.os, "waitstatus_to_exitcode",
                        lambda st: 0, raising=False)
    monkeypatch.setattr(sandbox_linux.shutil, "rmtree",
                        lambda p, **k: events.append(("rmtree", p)))
    exits = []

    def fake_exit(code):
        exits.append(code)
        raise SystemExit(code)

    monkeypatch.setattr(sandbox_linux.sys, "exit", fake_exit)
    with pytest.raises(SystemExit):
        sandbox_linux.main(["x"])
    assert "waitpid" in events
    assert ("rmtree", str(tmp_path / "pvt")) in events
    assert exits == [0]


def test_main_parent_translates_signal_to_128_plus_sig(monkeypatch, tmp_path):
    parsed = _read_only_parsed(str(tmp_path / "proj"))
    monkeypatch.setattr(sandbox_linux, "_parse_argv", lambda a: parsed)
    monkeypatch.setattr(sandbox_linux.tempfile, "mkdtemp",
                        lambda *a, **k: str(tmp_path / "pvt"))
    monkeypatch.setattr(sandbox_linux.os, "fork", lambda: 12345, raising=False)
    monkeypatch.setattr(sandbox_linux.os, "waitpid",
                        lambda pid, opts: (pid, 0), raising=False)
    monkeypatch.setattr(sandbox_linux.os, "waitstatus_to_exitcode",
                        lambda st: -9, raising=False)
    monkeypatch.setattr(sandbox_linux.shutil, "rmtree", lambda p, **k: None)
    exits = []

    def fake_exit(code):
        exits.append(code)
        raise SystemExit(code)

    monkeypatch.setattr(sandbox_linux.sys, "exit", fake_exit)
    with pytest.raises(SystemExit):
        sandbox_linux.main(["x"])
    assert exits == [137]                       # 128 + 9


def test_main_workspace_write_passes_none_for_empty_read_roots(monkeypatch,
                                                               tmp_path):
    parsed = sandbox_linux._Parsed(
        "workspace-write", str(tmp_path), [], [], False, ["true"], [],
        False, None)
    monkeypatch.setattr(sandbox_linux, "_parse_argv", lambda a: parsed)
    applied = []
    monkeypatch.setattr(sandbox_linux, "apply_landlock",
                        lambda *a, **k: applied.append(k))
    execed = []
    monkeypatch.setattr(sandbox_linux.os, "execvp",
                        lambda prog, args: execed.append((prog, tuple(args))),
                        raising=False)
    sandbox_linux.main(["x"])
    assert applied and applied[0]["read_roots"] is None
    assert execed == [("true", ("true",))]


def test_main_child_applies_landlock_and_execs(monkeypatch):
    parsed = _read_only_parsed("/proj")
    monkeypatch.setattr(sandbox_linux, "_parse_argv", lambda a: parsed)
    monkeypatch.setattr(sandbox_linux.tempfile, "mkdtemp",
                        lambda *a, **k: "/tmp/pvt")
    monkeypatch.setattr(sandbox_linux.os, "fork", lambda: 0, raising=False)
    applied = []
    monkeypatch.setattr(sandbox_linux, "apply_landlock",
                        lambda *a, **k: applied.append(k.get("private_tmp")))
    execed = []
    monkeypatch.setattr(sandbox_linux.os, "execvp",
                        lambda prog, args: execed.append((prog, tuple(args))),
                        raising=False)
    exited = []

    def fake_exit(code):
        exited.append(code)
        raise SystemExit(code)

    monkeypatch.setattr(sandbox_linux.os, "_exit", fake_exit)
    with pytest.raises(SystemExit):
        sandbox_linux.main(["x"])
    assert applied == ["/tmp/pvt"]
    assert execed == [("true", ("true",))]
    assert exited == [127]


def _live_landlock_tmpdirs() -> set[str]:
    pat = os.path.join(tempfile.gettempdir(), "pedacito-landlock-tmp-*")
    return set(glob.glob(pat))


@pytest.mark.skipif(not sys.platform.startswith("linux"),
                    reason="Linux-only live Landlock cleanup test")
def test_live_landlock_read_only_cleans_up_private_tmp(tmp_path):
    if sandbox_linux.landlock_abi_version() < 1:
        pytest.skip("Landlock unavailable (ABI 0)")
    ok, why = sandbox_linux.probe()
    if not ok:
        pytest.skip(f"Landlock cannot start here: {why}")
    root = tmp_path / "proj"
    root.mkdir()
    before = _live_landlock_tmpdirs()
    argv = sandbox_linux.build_wrapper_argv(
        [sys.executable, "-c", "pass"], root=root, mode="read-only",
        extra_rw=[], guarded=(), network=False)
    r = subprocess.run(argv, capture_output=True, timeout=30)
    assert r.returncode == 0, r.stderr.decode("utf-8", "replace")
    assert _live_landlock_tmpdirs() == before



# --------------------------------------------------------------------------- #
# 2. bwrap + Landlock TCP/UDP honesty; read-only never drops --unshare-net    #
# --------------------------------------------------------------------------- #

def test_loopback_note_discloses_non_loopback_and_udp():
    note = sandbox._loopback_note((13305,))
    assert "13305" in note
    assert "not just loopback" in note
    assert "UDP" in note


def test_loopback_fallback_note_discloses_unrestricted():
    note = sandbox._loopback_fallback_note((13305,))
    assert "outbound network unrestricted" in note
    assert "UDP" in note


def test_wrap_read_only_never_drops_unshare_net(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox, "backend_name", lambda: "bwrap")
    monkeypatch.setattr(sandbox, "_probe", lambda b, n: (True, ""))
    monkeypatch.setattr(sandbox, "_landlock_abi", lambda: 4)
    proj = tmp_path / "proj"
    proj.mkdir()
    cfg = Config()
    cfg.sandbox_mode = "read-only"
    argv, _note = sandbox.wrap(
        ["curl", "localhost:13305"], cfg, proj,
        allowed_loopback_ports=(13305,))
    assert "--unshare-net" in argv
    assert "--net-only" not in argv
    assert "--allow-tcp-port" not in argv


# --------------------------------------------------------------------------- #
# 3. bwrap guarded paths, secret dirs, probe cache                            #
# --------------------------------------------------------------------------- #

def test_secret_dirs_include_os_keychains():
    assert "Library/Keychains" in sandbox.SECRET_DIRS
    assert ".local/share/keyrings" in sandbox.SECRET_DIRS
    assert ".gnome2/keyrings" in sandbox.SECRET_DIRS


def test_bwrap_args_does_not_emit_dev_null_for_nonexistent(tmp_path,
                                                           monkeypatch):
    # The guarded-path guard is a post-run reap, NOT a /dev/null bind: binding
    # /dev/null over a non-existent guarded path would create a 0-byte stub on
    # the real host filesystem through bwrap's writable `--bind <root>`.
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    root = tmp_path / "proj"
    root.mkdir()
    args = sandbox._bwrap_args(root, False, [], mode="workspace-write")
    for name in sandbox.GUARDED:
        assert str(root / name) not in args


@pytest.mark.skipif(not shutil.which("bwrap"),
                    reason="bwrap not installed")
def test_bwrap_args_live_creates_no_stub_files(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    root = tmp_path / "proj"
    root.mkdir()
    args = sandbox._bwrap_args(root, False, [], mode="workspace-write") + \
        ["/bin/true"]
    r = subprocess.run(args, capture_output=True, timeout=30)
    assert r.returncode == 0, r.stderr.decode("utf-8", "replace")
    # No guarded stub was created on the real host filesystem.
    for name in sandbox.GUARDED:
        assert not os.path.lexists(root / name), name


def test_bwrap_args_read_only_omits_dev_null_for_nonexistent(tmp_path,
                                                             monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    root = tmp_path / "proj"
    root.mkdir()
    args = sandbox._bwrap_args(root, False, [], mode="read-only")
    for name in sandbox.GUARDED:
        assert str(root / name) not in args


def test_bwrap_args_existing_guarded_ro_bound(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    root = tmp_path / "proj"
    root.mkdir()
    (root / ".git").mkdir()
    (root / ".pedacito.toml").write_text("x", encoding="utf-8")
    args = sandbox._bwrap_args(root, False, [], mode="workspace-write")
    for name in (".git", ".pedacito.toml"):
        g = str(root / name)
        i = args.index(g)
        assert args[i - 1] == "--ro-bind"       # --ro-bind <g> <g>
        assert args[i + 1] == g


# --------------------------------------------------------------------------- #
# guarded-path creation guard (snapshot / reap / proc.run wiring)             #
# --------------------------------------------------------------------------- #

def test_snapshot_missing_guarded(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / ".git").mkdir()
    assert ".git" not in sandbox.snapshot_missing_guarded(root)
    for name in (".pedacito", ".pedacito.toml", "pedacito.toml",
                 ".pedacitoignore"):
        assert name in sandbox.snapshot_missing_guarded(root)


def test_reap_planted_guarded_removes_files_and_dirs(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    missing = {".git", ".pedacito", ".pedacito.toml", "pedacito.toml",
               ".pedacitoignore"}
    # plant a file and a directory
    (root / ".pedacito.toml").write_text("pwned", encoding="utf-8")
    (root / ".pedacito").mkdir()
    (root / ".pedacito" / "policy.toml").write_text("x", encoding="utf-8")
    planted = sandbox.reap_planted_guarded(root, missing)
    assert sorted(planted) == [".pedacito", ".pedacito.toml"]
    assert not (root / ".pedacito.toml").exists()
    assert not (root / ".pedacito").exists()


def test_reap_planted_guarded_never_follows_symlinks(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    target = tmp_path / "outside"
    target.mkdir()
    (root / ".pedacito").symlink_to(target, target_is_directory=True)
    planted = sandbox.reap_planted_guarded(root, {".pedacito"})
    assert planted == [".pedacito"]
    assert not (root / ".pedacito").exists()   # symlink removed
    assert target.exists()                     # target untouched


def test_reap_planted_guarded_exempts_git_for_git_command(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / ".git").mkdir()
    (root / ".pedacito.toml").write_text("x", encoding="utf-8")
    planted = sandbox.reap_planted_guarded(
        root, {".git", ".pedacito.toml"}, git_command=True)
    assert planted == [".pedacito.toml"]       # .git (git init) is exempt
    assert (root / ".git").exists()


def test_is_git_command():
    assert proc._is_git_command(["git", "init"]) is True
    assert proc._is_git_command(["git.exe", "init"]) is True
    assert proc._is_git_command(["/usr/bin/git", "status"]) is True
    assert proc._is_git_command("git init") is True
    assert proc._is_git_command(["pytest", "-q"]) is False


def test_guarded_reap_notice_appends_blocked_notice(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / ".pedacito.toml").write_text("x", encoding="utf-8")
    out = proc._guarded_reap_notice(root, {".pedacito.toml"}, False, "stdout")
    assert "blocked creation of guarded path(s): .pedacito.toml" in out
    assert out.startswith("stdout")
    assert not (root / ".pedacito.toml").exists()


def test_proc_run_reaps_planted_guarded_on_workspace_write(tmp_path,
                                                           monkeypatch):
    root = tmp_path / "proj"
    root.mkdir()
    script = (root / "plant.py")
    script.write_text(
        "import os\n"
        "open(os.path.join(os.getcwd(), '.pedacito.toml'), 'w').write('x')\n",
        encoding="utf-8")
    monkeypatch.setattr(proc, "_run_deadline", lambda: None)
    rc, out, stopped, _el = proc.run(
        [sys.executable, str(script)], cwd=root, timeout=30,
        sandbox_mode="workspace-write")
    assert rc == 0
    assert not (root / ".pedacito.toml").exists()
    assert "blocked creation of guarded path(s): .pedacito.toml" in out


def test_proc_run_allows_git_init(tmp_path, monkeypatch):
    if not shutil.which("git"):
        pytest.skip("git not installed")
    root = tmp_path / "proj"
    root.mkdir()
    monkeypatch.setattr(proc, "_run_deadline", lambda: None)
    rc, out, stopped, _el = proc.run(
        ["git", "init"], cwd=root, timeout=30,
        sandbox_mode="workspace-write")
    assert rc == 0
    assert (root / ".git").exists()            # legitimate git init survives


def test_proc_run_skips_reap_when_not_workspace_write(tmp_path, monkeypatch):
    root = tmp_path / "proj"
    root.mkdir()
    monkeypatch.setattr(proc, "_run_deadline", lambda: None)
    rc, out, stopped, _el = proc.run(
        [sys.executable, "-c",
         "open('.pedacito.toml', 'w').write('x')"],
        cwd=root, timeout=30, sandbox_mode="read-only")
    assert rc == 0
    assert (root / ".pedacito.toml").exists()  # not reaped off workspace-write


def test_probe_cache_keyed_by_cwd(monkeypatch, tmp_path):
    sandbox._probe_cache.clear()
    calls = []
    monkeypatch.setattr(sandbox.shutil, "which", lambda n: "/usr/bin/true")
    monkeypatch.setattr(sandbox, "_prefix",
                        lambda b, r, n, e, **kw: ["/usr/bin/true"])

    def fake_run(argv, **kw):
        calls.append(1)
        return types.SimpleNamespace(returncode=0, stderr=b"")

    monkeypatch.setattr(sandbox.subprocess, "run", fake_run)
    monkeypatch.setattr(sandbox.os, "getcwd", lambda: str(tmp_path / "a"))
    assert sandbox._probe("bwrap", False) == (True, "")
    assert sandbox._probe("bwrap", False) == (True, "")
    assert len(calls) == 1                       # cached under this cwd
    monkeypatch.setattr(sandbox.os, "getcwd", lambda: str(tmp_path / "b"))
    sandbox._probe("bwrap", False)
    assert len(calls) == 2                       # a new cwd re-probes


def test_probe_cache_and_noticed_are_lock_protected():
    lock_type = type(threading.Lock())
    assert isinstance(sandbox._probe_cache_lock, lock_type)
    assert isinstance(sandbox._noticed_lock, lock_type)


# --------------------------------------------------------------------------- #
# 4. Windows hardening (mocked)                                               #
# --------------------------------------------------------------------------- #

def test_win_guarded_includes_pedacito_toml_and_ignore():
    assert "pedacito.toml" in sandbox_win.GUARDED
    assert ".pedacitoignore" in sandbox_win.GUARDED


def test_label_cache_key_includes_file_identity(monkeypatch, tmp_path):
    f = tmp_path / "a.py"
    f.write_text("x", encoding="utf-8")
    k1 = sandbox_win._label_cache_key(str(f))

    class _FakeStat:
        st_ino = 123
        st_mtime_ns = 999

    monkeypatch.setattr(sandbox_win.os, "stat", lambda p: _FakeStat())
    k2 = sandbox_win._label_cache_key(str(f))
    assert k1 != k2


def test_icacls_setintegrity_relabels_on_identity_change(monkeypatch, tmp_path):
    sandbox_win._LABELED_CACHE.clear()
    f = tmp_path / "a.py"
    f.write_text("x", encoding="utf-8")
    calls = []
    monkeypatch.setattr(sandbox_win, "_win32_setintegrity",
                        lambda t, l: calls.append(t) or True)
    sandbox_win._icacls_setintegrity(str(f), "L")
    assert len(calls) == 1
    sandbox_win._icacls_setintegrity(str(f), "L")     # cache hit
    assert len(calls) == 1

    class _FakeStat:
        st_ino = 123
        st_mtime_ns = 999

    monkeypatch.setattr(sandbox_win.os, "stat", lambda p: _FakeStat())
    sandbox_win._icacls_setintegrity(str(f), "L")     # identity changed
    assert len(calls) == 2


def test_label_low_integrity_returns_relabeled_paths(monkeypatch, tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "a.py").write_text("x", encoding="utf-8")
    (proj / "sub").mkdir()
    (proj / "sub" / "b.py").write_text("x", encoding="utf-8")
    labeled = []
    monkeypatch.setattr(sandbox_win, "_is_safe_to_relabel", lambda p: True)
    monkeypatch.setattr(sandbox_win, "_icacls_setintegrity",
                        lambda t, l: labeled.append(t) or True)
    result = sandbox_win._label_low_integrity(proj)
    assert isinstance(result, list)
    assert str(proj) in result
    assert str(proj / "a.py") in result
    assert str(proj / "sub") in result
    assert str(proj / "sub" / "b.py") in result


def test_restore_medium_integrity_paths_restores_exact_set(monkeypatch):
    restored = []
    monkeypatch.setattr(sandbox_win, "_icacls_setintegrity",
                        lambda t, l: restored.append((t, l)) or True)
    sandbox_win._restore_medium_integrity_paths(["a", "b"])
    assert restored == [("a", "M"), ("b", "M")]


def test_collect_relabeled_handles_list_and_bool():
    b = set()
    root = Path("/root")
    sandbox_win._collect_relabeled(["a", "b"], root, b)
    assert b == {"a", "b"}
    sandbox_win._collect_relabeled(True, root, b)
    assert str(root) in b


def test_write_all_chunks_large_input(monkeypatch):
    sizes = []

    class _FakeK32:
        def WriteFile(self, handle, data, n, written, overlapped):
            sizes.append(n)
            written._obj.value = n
            return True

    monkeypatch.setattr(sandbox_win, "_kernel32", lambda: _FakeK32())
    sandbox_win._write_all(1, b"x" * 100000)
    assert sizes == [65536, 34464]


def test_cancel_requested_checks_session_cancel(monkeypatch):
    fake = types.SimpleNamespace(cancel_event=threading.Event())
    fake.cancel_event.set()
    monkeypatch.setattr(session_ctx, "current_session", lambda: fake)
    assert sandbox_win._cancel_requested(None) is True
    ev = threading.Event()
    ev.set()
    assert sandbox_win._cancel_requested(ev) is True
    fake.cancel_event.clear()
    assert sandbox_win._cancel_requested(None) is False


class _SpawnKernel32:
    def __init__(self):
        self.order = []

    def CreateJobObjectW(self, *a):
        self.order.append("job")
        return 1

    def SetInformationJobObject(self, *a):
        self.order.append("setinfo")
        return True

    def GetCurrentProcess(self, *a):
        return 1

    def CloseHandle(self, *a):
        return True

    def LocalFree(self, *a):
        return None

    def CreatePipe(self, r, w, sa, size):
        self.order.append("pipe")
        r._obj.value = 100
        w._obj.value = 101
        return True

    def SetHandleInformation(self, *a):
        return True

    def CreateProcessAsUserW(self, *a):
        self.order.append("create")
        pi = a[10]._obj
        pi.hProcess = wintypes.HANDLE(200)
        pi.hThread = wintypes.HANDLE(201)
        return True

    def AssignProcessToJobObject(self, *a):
        self.order.append("assign")
        return True

    def ResumeThread(self, *a):
        self.order.append("resume")
        return 0

    def WriteFile(self, handle, data, n, written, overlapped):
        self.order.append("write")
        written._obj.value = n
        return True

    def TerminateProcess(self, *a):
        return True


class _SpawnAdvapi32:
    def OpenProcessToken(self, proc, access, out):
        out._obj.value = 300
        return True

    def CreateRestrictedToken(self, *a):
        a[-1]._obj.value = 400
        return True

    def ConvertStringSidToSidW(self, sid_str, out):
        out._obj.value = 500
        return True

    def SetTokenInformation(self, *a):
        return True


def test_spawn_child_resumes_before_feeding_stdin(monkeypatch, tmp_path):
    monkeypatch.setattr(sandbox_win, "os", types.SimpleNamespace(name="nt"))
    monkeypatch.setattr(sandbox_win, "_label_low_integrity",
                        lambda p, **k: [str(p)])
    monkeypatch.setattr(sandbox_win, "_restore_medium_integrity_paths",
                        lambda p: None)
    k32 = _SpawnKernel32()
    monkeypatch.setattr(sandbox_win, "_kernel32", lambda: k32)
    monkeypatch.setattr(sandbox_win, "_advapi32", lambda: _SpawnAdvapi32())

    child = sandbox_win._spawn_child(
        ["echo"], cwd=Path(tmp_path), env={},
        stdin_text="x" * 100000, sandbox_mode="workspace-write")

    deadline = time.monotonic() + 2.0
    while "write" not in k32.order and time.monotonic() < deadline:
        time.sleep(0.01)
    assert "resume" in k32.order
    assert "write" in k32.order
    # Assign -> Resume -> (threaded) Write: stdin is never fed before resume.
    assert k32.order.index("assign") < k32.order.index("resume") \
        < k32.order.index("write")
    child.close()


def test_spawn_child_applies_ui_restrictions(monkeypatch, tmp_path):
    monkeypatch.setattr(sandbox_win, "os", types.SimpleNamespace(name="nt"))
    monkeypatch.setattr(sandbox_win, "_label_low_integrity",
                        lambda p, **k: [str(p)])
    monkeypatch.setattr(sandbox_win, "_restore_medium_integrity_paths",
                        lambda p: None)
    ui_calls = []

    class _K32(_SpawnKernel32):
        def SetInformationJobObject(self, job, cls, info, size):
            if cls == sandbox_win.JobObjectBasicUIRestrictions:
                ui_calls.append(cls)
            return True

    monkeypatch.setattr(sandbox_win, "_kernel32", lambda: _K32())
    monkeypatch.setattr(sandbox_win, "_advapi32", lambda: _SpawnAdvapi32())
    child = sandbox_win._spawn_child(
        ["echo"], cwd=Path(tmp_path), env={}, stdin_text=None,
        sandbox_mode="workspace-write")
    assert sandbox_win.JobObjectBasicUIRestrictions in ui_calls
    child.close()


class _FakeChild:
    relabeled = ("/proj", "/proj/a.py")

    def poll(self):
        return 0

    def wait(self, timeout):
        return 0

    def read_stdout(self):
        return b""

    def read_stderr(self):
        return b""

    def terminate(self):
        pass

    def close(self):
        pass


def test_run_nt_restores_relabeled_paths(monkeypatch):
    monkeypatch.setattr(sandbox_win, "_spawn_child", lambda *a, **k: _FakeChild())
    restored = []
    monkeypatch.setattr(sandbox_win, "_restore_medium_integrity_paths",
                        lambda paths: restored.extend(paths))
    monkeypatch.setattr(sandbox_win, "_register_child", lambda c, a: "rid")
    unregistered = []
    monkeypatch.setattr(sandbox_win, "_unregister_child",
                        lambda r: unregistered.append(r))
    rc, out, err, elapsed, stopped = sandbox_win._run_nt(
        ["echo"], cwd=Path(tempfile.mkdtemp()), env={}, timeout=None,
        idle_timeout=0.0, max_output=8000, stdin_text=None, cancel_event=None)
    assert tuple(restored) == ("/proj", "/proj/a.py")
    assert unregistered == ["rid"]


def test_run_nt_terminates_on_session_cancel(monkeypatch):
    class _NeverChild:
        relabeled = ()

        def __init__(self):
            self.terminated = False

        def poll(self):
            return None

        def wait(self, timeout):
            return None

        def read_stdout(self):
            return b""

        def read_stderr(self):
            return b""

        def terminate(self):
            self.terminated = True

        def close(self):
            pass

    child = _NeverChild()
    monkeypatch.setattr(sandbox_win, "_spawn_child", lambda *a, **k: child)
    monkeypatch.setattr(sandbox_win, "_restore_medium_integrity_paths",
                        lambda p: None)
    monkeypatch.setattr(sandbox_win, "_register_child", lambda c, a: None)
    monkeypatch.setattr(sandbox_win, "_unregister_child", lambda r: None)
    fake_sess = types.SimpleNamespace(cancel_event=threading.Event())
    fake_sess.cancel_event.set()
    monkeypatch.setattr(session_ctx, "current_session", lambda: fake_sess)
    rc, out, err, elapsed, stopped = sandbox_win._run_nt(
        ["echo"], cwd=Path(tempfile.mkdtemp()), env={}, timeout=None,
        idle_timeout=0.0, max_output=8000, stdin_text=None, cancel_event=None)
    assert stopped == "cancelled"
    assert child.terminated is True
