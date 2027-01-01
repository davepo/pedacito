"""WP-7104: Linux (bwrap / Landlock) & macOS (seatbelt) kernel sandbox parity,
independent `approval_policy` x `sandbox_mode`, and network-off-by-default.

The mocked tests run on every platform; the Linux-only bits (Landlock ABI,
`backend_name` bwrap -> landlock fallback) are exercised through monkeypatched
collaborators so they never need a real kernel.
"""

from __future__ import annotations

import ctypes
import errno
import json
import os
import shutil
import subprocess
import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import proc, sandbox, sandbox_linux, sandbox_win  # noqa: E402
from pedacito import config as config_mod  # noqa: E402
from pedacito.config import Config, EXEC_FIELDS  # noqa: E402
from pedacito.policy import (  # noqa: E402
    PolicyEngine,
    PolicyRequest,
    narrow_sandbox_mode,
)


@pytest.fixture
def iso_home(tmp_path, monkeypatch):
    """Point the user config + trust ledger at a private tmp home."""
    home = tmp_path / "home"
    (home / ".config" / "pedacito").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setattr(config_mod, "USER_CONFIG",
                        home / ".config" / "pedacito" / "config.toml")
    for var in [k for k in os.environ if k.startswith("PEDACITO_")]:
        monkeypatch.delenv(var)
    return home


@pytest.fixture(autouse=True)
def _restore_sandbox_probe_cache():
    """Never leak a monkeypatched backend probe into the rest of the suite.

    ``sandbox._linux_backend`` is a process-global cache: a test that patches
    the availability probes and calls ``backend_name()`` otherwise leaves
    "landlock" (or "") cached, and every later sandboxed ``tool_run`` in the
    suite would then be wrapped in ``python -m pedacito.sandbox_linux`` --
    which cannot import pedacito from a temp cwd in a dev checkout (WP-9319
    phase-5 integration). Reset the cache after every test in this file.
    """
    yield
    sandbox.reset_linux_probe()
    sandbox._probe_cache.clear()


# --------------------------------------------------------------------------- #
# effective_sandbox_mode backwards compatibility                              #
# --------------------------------------------------------------------------- #

def test_effective_sandbox_mode_backcompat():
    cfg = Config()
    assert sandbox.effective_sandbox_mode(cfg) == "workspace-write"
    cfg.sandbox = False
    assert sandbox.effective_sandbox_mode(cfg) == "off"
    cfg.sandbox = True
    for mode in ("read-only", "workspace-write", "danger-full-access", "off"):
        cfg.sandbox_mode = mode
        assert sandbox.effective_sandbox_mode(cfg) == mode
    cfg.sandbox_mode = "bogus"
    assert sandbox.effective_sandbox_mode(cfg) == "workspace-write"


def test_status_reports_off_and_danger_full_access():
    cfg = Config()
    cfg.sandbox = False
    assert sandbox.status(cfg)[0] == "off"
    cfg.sandbox = True
    cfg.sandbox_mode = "danger-full-access"
    state, detail = sandbox.status(cfg)
    assert state == "off" and "danger-full-access" in detail
    cfg.sandbox_mode = "off"
    assert sandbox.status(cfg)[0] == "off"


# --------------------------------------------------------------------------- #
# _bwrap_args read-only vs workspace-write                                    #
# --------------------------------------------------------------------------- #

def test_bwrap_args_read_only_vs_workspace_write(tmp_path, monkeypatch):
    root = tmp_path / "proj"
    root.mkdir()
    (root / ".git").mkdir()
    extra = tmp_path / "extra"
    extra.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))

    ro = sandbox._bwrap_args(root, False, [extra], mode="read-only")
    assert "--unshare-net" in ro
    i = ro.index(str(root))
    assert ro[i - 1] == "--ro-bind"           # root mounted read-only
    assert str(extra) not in ro                # extra_rw omitted in read-only
    assert str(root / ".git") in ro            # GUARDED still read-only

    ww = sandbox._bwrap_args(root, False, [extra], mode="workspace-write")
    assert ww[ww.index(str(root)) - 1] == "--bind"
    assert ww[ww.index(str(extra)) - 1] == "--bind"
    assert "--unshare-net" in ww

    # network=True drops --unshare-net in both modes
    assert "--unshare-net" not in sandbox._bwrap_args(
        root, True, [], mode="read-only")
    assert "--unshare-net" not in sandbox._bwrap_args(
        root, True, [], mode="workspace-write")


def test_bwrap_args_hide_secret_dirs(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    (home / ".netrc").write_text("machine x\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    root = tmp_path / "proj"
    root.mkdir()
    args = sandbox._bwrap_args(root, False, [], mode="workspace-write")
    assert str((home / ".ssh").resolve()) in args
    assert str((home / ".netrc").resolve()) in args


# --------------------------------------------------------------------------- #
# seatbelt_profile read-only vs workspace-write                               #
# --------------------------------------------------------------------------- #

def _allow_line(profile: str) -> str:
    return [l for l in profile.splitlines()
            if l.startswith("(allow file-write*")][0]


def test_seatbelt_profile_read_only_omits_project(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / ".git").mkdir()
    canon = sandbox._sbpl(sandbox._seatbelt_canonical(root))

    ro = sandbox.seatbelt_profile(root, False, [], mode="read-only")
    assert "(deny network*)" in ro
    assert f"(subpath {canon})" not in _allow_line(ro)
    assert f'(deny file-write* (subpath {sandbox._sbpl(str(root / ".git"))}))' in ro
    private_tmp = sandbox._sbpl(sandbox._seatbelt_canonical(Path("/private/tmp")))
    assert f"(subpath {private_tmp})" in _allow_line(ro)

    ww = sandbox.seatbelt_profile(root, False, [], mode="workspace-write")
    assert f"(subpath {canon})" in _allow_line(ww)
    assert "(deny network*)" in ww

    # network=True drops (deny network*)
    assert "(deny network*)" not in sandbox.seatbelt_profile(
        root, True, [], mode="read-only")


def test_seatbelt_profile_hides_secret_dirs(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    root = tmp_path / "proj"
    root.mkdir()
    prof = sandbox.seatbelt_profile(root, False, [], mode="workspace-write")
    expected = sandbox._sbpl(str((home / ".ssh").resolve()))
    assert f"(deny file-read* (subpath {expected}))" in prof


# --------------------------------------------------------------------------- #
# sandbox_linux (pure-Python Landlock)                                        #
# --------------------------------------------------------------------------- #

def test_landlock_abi_version_zero_off_linux():
    if sys.platform.startswith("linux"):
        pytest.skip("Linux runs the real Landlock ABI probe")
    assert sandbox_linux.landlock_abi_version() == 0
    ok, why = sandbox_linux.probe()
    assert ok is False and "not Linux" in why


def test_build_wrapper_argv_structure():
    argv = sandbox_linux.build_wrapper_argv(
        ["echo", "hi"], root=Path("/proj"), mode="read-only",
        extra_rw=[Path("/extra")], guarded=(".git", ".pedacito"), network=False)
    assert argv[0] == sys.executable
    assert argv[1:3] == ["-m", "pedacito.sandbox_linux"]
    assert argv[argv.index("--mode") + 1] == "read-only"
    assert argv[argv.index("--root") + 1] == str(Path("/proj"))
    assert argv[argv.index("--rw") + 1] == str(Path("/extra"))
    assert argv[argv.index("--guarded") + 1] == ".git"
    assert "--network" not in argv
    assert argv[-3:] == ["--", "echo", "hi"]


def test_build_wrapper_argv_network_flag():
    argv = sandbox_linux.build_wrapper_argv(
        ["x"], root=Path("/proj"), mode="workspace-write",
        extra_rw=[], guarded=(), network=True)
    assert "--network" in argv


def test_backend_name_linux_prefers_bwrap(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    sandbox.reset_linux_probe()
    sandbox._probe_cache.clear()
    monkeypatch.setattr(shutil, "which", lambda name: name == "bwrap")
    monkeypatch.setattr(sandbox, "_probe", lambda b, n: (True, ""))
    assert sandbox.backend_name() == "bwrap"


def test_backend_name_linux_falls_back_to_landlock(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    sandbox.reset_linux_probe()
    sandbox._probe_cache.clear()
    # bwrap is installed but cannot start (user namespaces disabled).
    monkeypatch.setattr(shutil, "which", lambda name: name == "bwrap")
    monkeypatch.setattr(sandbox, "_probe", lambda b, n: (False, "namespaces"))
    monkeypatch.setattr(sandbox_linux, "probe", lambda: (True, ""))
    assert sandbox.backend_name() == "landlock"


def test_backend_name_linux_none_when_both_fail(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    sandbox.reset_linux_probe()
    sandbox._probe_cache.clear()
    monkeypatch.setattr(shutil, "which", lambda name: None)
    monkeypatch.setattr(sandbox_linux, "probe", lambda: (False, "ABI 0"))
    assert sandbox.backend_name() == ""


def test_reset_linux_probe(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    sandbox.reset_linux_probe()
    sandbox._probe_cache.clear()
    monkeypatch.setattr(shutil, "which", lambda name: None)
    monkeypatch.setattr(sandbox_linux, "probe", lambda: (True, ""))
    assert sandbox.backend_name() == "landlock"
    sandbox.reset_linux_probe()
    assert sandbox._linux_backend is None


def test_shadow_network_isolation_honesty(monkeypatch):
    cfg = Config()
    for backend, expected in [("bwrap", True), ("seatbelt", True),
                              ("win_restricted", False), ("landlock", False),
                              ("", False)]:
        monkeypatch.setattr(sandbox, "backend_name", lambda b=backend: b)
        assert sandbox.shadow_network_isolation(cfg) is expected, backend
    monkeypatch.setattr(sandbox, "backend_name", lambda: "bwrap")
    cfg.sandbox_network = True
    assert sandbox.shadow_network_isolation(cfg) is False
    cfg.sandbox_network = False
    cfg.sandbox_mode = "danger-full-access"
    assert sandbox.shadow_network_isolation(cfg) is False
    cfg.sandbox_mode = "off"
    assert sandbox.shadow_network_isolation(cfg) is False


def test_wrap_routes_landlock_backend(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "linux")
    sandbox.reset_linux_probe()
    sandbox._probe_cache.clear()
    monkeypatch.setattr(shutil, "which", lambda name: None)
    monkeypatch.setattr(sandbox_linux, "probe", lambda: (True, ""))
    cfg = Config()
    argv, note = sandbox.wrap(["echo", "hi"], cfg, tmp_path)
    assert argv[0] == sys.executable
    assert argv[1:3] == ["-m", "pedacito.sandbox_linux"]
    assert argv[-2:] == ["echo", "hi"]


# --------------------------------------------------------------------------- #
# win_restricted read-only omits project relabeling                           #
# --------------------------------------------------------------------------- #

class _FakeKernel32:
    def CreateJobObjectW(self, *a):
        return 0


class _FakeAdvapi32:
    pass


def _relabel_paths(monkeypatch, tmp_path, sandbox_mode, *, writable_dirs=()):
    relabeled = []
    restored = []
    monkeypatch.setattr(sandbox_win, "os", types.SimpleNamespace(name="nt"))
    monkeypatch.setattr(
        sandbox_win, "_label_low_integrity",
        lambda p: relabeled.append(str(Path(p))) or True)
    monkeypatch.setattr(
        sandbox_win, "_restore_medium_integrity",
        lambda p: restored.append(str(Path(p))))
    # Only the scratch dir counts as "under temp" for the read-only test, so
    # the project root is never relabeled there.
    monkeypatch.setattr(sandbox_win, "_under_temp",
                        lambda p: str(Path(p)) == str(tmp_path / "scratch"))
    monkeypatch.setattr(sandbox_win, "_kernel32", lambda: _FakeKernel32())
    monkeypatch.setattr(sandbox_win, "_advapi32", lambda: _FakeAdvapi32())
    monkeypatch.setattr(sandbox_win.ctypes, "get_last_error",
                        lambda: 5, raising=False)
    proj = tmp_path / "proj"
    proj.mkdir()
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    dirs = writable_dirs if writable_dirs else (scratch,)
    with pytest.raises(OSError):
        sandbox_win._spawn_child(["echo", "hi"], cwd=proj, env={},
                                 stdin_text=None, writable_dirs=dirs,
                                 sandbox_mode=sandbox_mode)
    return str(proj), str(scratch), relabeled, restored


def test_win_read_only_omits_project_relabel(monkeypatch, tmp_path):
    proj, scratch, relabeled, restored = _relabel_paths(
        monkeypatch, tmp_path, sandbox_mode="read-only")
    assert proj not in relabeled
    assert scratch in relabeled
    # read-only restores the project root to Medium Integrity (undoing a prior
    # Low label so the Low-Integrity child can never write the workspace).
    assert proj in restored


def test_win_read_only_never_relabels_non_temp_writable_dirs(monkeypatch,
                                                              tmp_path):
    proj, scratch, relabeled, restored = _relabel_paths(
        monkeypatch, tmp_path, sandbox_mode="read-only",
        writable_dirs=(tmp_path / "scratch", tmp_path / "extra"))
    # `extra` (a writable dir NOT under temp) is never relabeled Low.
    assert str(tmp_path / "extra") not in relabeled
    assert proj not in relabeled
    assert scratch in relabeled
    assert proj in restored


def test_win_workspace_write_relabels_project(monkeypatch, tmp_path):
    proj, scratch, relabeled, restored = _relabel_paths(
        monkeypatch, tmp_path, sandbox_mode="workspace-write")
    assert proj in relabeled
    assert scratch in relabeled
    # workspace-write does not restore cwd to Medium (it is relabeled Low).
    assert restored == []


def test_proc_run_threads_sandbox_mode(monkeypatch, tmp_path):
    seen = {}

    def fake_windows_sandboxed(*a, **k):
        seen["sandbox_mode"] = k.get("sandbox_mode")
        return 0, "ok", "", 0.0

    monkeypatch.setattr(proc, "_run_deadline", lambda: None)
    monkeypatch.setattr(proc, "os", types.SimpleNamespace(name="nt"))
    monkeypatch.setattr(proc, "_run_windows_sandboxed", fake_windows_sandboxed)
    proc.run(["echo", "hi"], cwd=tmp_path, windows_sandbox=True,
             sandbox_mode="read-only")
    assert seen["sandbox_mode"] == "read-only"


# --------------------------------------------------------------------------- #
# EXEC_FIELDS blocks untrusted .pedacito.toml                                 #
# --------------------------------------------------------------------------- #

def test_sandbox_mode_is_exec_field():
    assert "sandbox_mode" in EXEC_FIELDS


def test_untrusted_config_cannot_set_sandbox_mode(iso_home, tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / ".pedacito.toml").write_text(
        'sandbox_mode = "danger-full-access"\n'
        'sandbox = false\n', encoding="utf-8")
    cfg = config_mod.load(root=proj, require_hardware=False)
    assert cfg.sandbox_mode == "workspace-write"
    assert cfg.sandbox is True


# --------------------------------------------------------------------------- #
# managed team policy narrows sandbox_mode                                   #
# --------------------------------------------------------------------------- #

def test_narrow_sandbox_mode():
    assert narrow_sandbox_mode("workspace-write", "read-only") == "read-only"
    assert narrow_sandbox_mode("read-only", "workspace-write") == "read-only"
    assert narrow_sandbox_mode("workspace-write", "danger-full-access") \
        == "workspace-write"
    assert narrow_sandbox_mode("workspace-write", "off") == "workspace-write"
    assert narrow_sandbox_mode("workspace-write", "bogus") == "workspace-write"
    assert narrow_sandbox_mode("workspace-write", "") == "workspace-write"
    assert narrow_sandbox_mode("bogus", "read-only") == "read-only"


def test_managed_policy_narrows_sandbox_mode(monkeypatch):
    from pedacito import team_policy
    monkeypatch.setattr(team_policy, "load_managed_policy",
                        lambda: {"policy": {"sandbox_mode": "read-only"}})
    cfg = Config()
    cfg.sandbox_mode = "workspace-write"
    engine = PolicyEngine(cfg, None)
    assert engine.sandbox_mode == "read-only"


def test_managed_policy_cannot_widen_sandbox_mode(monkeypatch):
    from pedacito import team_policy
    monkeypatch.setattr(team_policy, "load_managed_policy",
                        lambda: {"sandbox_mode": "workspace-write"})
    cfg = Config()
    cfg.sandbox_mode = "read-only"
    engine = PolicyEngine(cfg, None)
    assert engine.sandbox_mode == "read-only"


# --------------------------------------------------------------------------- #
# approval_policy x sandbox_mode matrix                                       #
# --------------------------------------------------------------------------- #

APPROVALS = ("ask", "never", "auto-safe", "auto-classified")
SANDBOXES = ("read-only", "workspace-write", "danger-full-access", "off")


@pytest.mark.parametrize("approval", APPROVALS)
@pytest.mark.parametrize("sandbox_mode", SANDBOXES)
def test_matrix_approval_x_sandbox(approval, sandbox_mode):
    cfg = Config()
    cfg.permission_mode = "workspace-write"
    cfg.approval_policy = approval
    cfg.sandbox_mode = sandbox_mode
    engine = PolicyEngine(cfg, None)

    wd = engine.evaluate(PolicyRequest("write", "a.py"))
    if sandbox_mode == "read-only":
        assert wd.decision == "deny"
        assert wd.matched_rule == "sandbox_mode:read-only"
    else:
        assert wd.decision == "allow", (approval, sandbox_mode, wd)

    rd = engine.evaluate(PolicyRequest("run", "pytest -q"))
    assert rd.decision == "allow"
    assert rd.requires_sandbox is (sandbox_mode in ("read-only",
                                                    "workspace-write"))


def test_read_only_denies_delete_and_sensitive_write():
    cfg = Config()
    cfg.sandbox_mode = "read-only"
    engine = PolicyEngine(cfg, None)
    for cap in ("delete", "sensitive_write"):
        d = engine.evaluate(PolicyRequest(cap, "a.py"))
        assert d.decision == "deny" and d.matched_rule == "sandbox_mode:read-only"


def test_policy_engine_exposes_sandbox_mode():
    cfg = Config()
    cfg.sandbox_mode = "danger-full-access"
    assert PolicyEngine(cfg, None).sandbox_mode == "danger-full-access"
    cfg.sandbox_mode = "off"
    cfg.sandbox = False
    assert PolicyEngine(cfg, None).sandbox_mode == "off"


# --------------------------------------------------------------------------- #
# CLI --sandbox-mode flag                                                     #
# --------------------------------------------------------------------------- #

def test_cli_sandbox_mode_flag():
    from pedacito.cli.parser import build_parser
    parser = build_parser()
    args = parser.parse_args(["ask", "--sandbox-mode", "read-only",
                              "-t", "hi", "."])
    assert args.sandbox_mode == "read-only"
    args = parser.parse_args(["goal", "--sandbox-mode", "off", "-c", "hi"])
    assert args.sandbox_mode == "off"
    args = parser.parse_args(["auto", "--sandbox-mode", "danger-full-access",
                              "."])
    assert args.sandbox_mode == "danger-full-access"
    args = parser.parse_args(["tui", "--sandbox-mode", "workspace-write"])
    assert args.sandbox_mode == "workspace-write"


# --------------------------------------------------------------------------- #
# Tier 1 audit regressions                                                    #
# --------------------------------------------------------------------------- #

# Finding 1: Landlock directory-only access masking on non-directory paths.

def test_landlock_masks_directory_only_bits_on_files():
    fs, _net = sandbox_linux._handled_access(4, False)
    masked = sandbox_linux._mask_directory_only(fs, is_dir=False)
    for bit in (sandbox_linux.LANDLOCK_ACCESS_FS_READ_DIR,
                sandbox_linux.LANDLOCK_ACCESS_FS_REMOVE_DIR,
                sandbox_linux.LANDLOCK_ACCESS_FS_REMOVE_FILE,
                sandbox_linux.LANDLOCK_ACCESS_FS_MAKE_CHAR,
                sandbox_linux.LANDLOCK_ACCESS_FS_MAKE_DIR,
                sandbox_linux.LANDLOCK_ACCESS_FS_MAKE_REG,
                sandbox_linux.LANDLOCK_ACCESS_FS_MAKE_SOCK,
                sandbox_linux.LANDLOCK_ACCESS_FS_MAKE_FIFO,
                sandbox_linux.LANDLOCK_ACCESS_FS_MAKE_BLOCK,
                sandbox_linux.LANDLOCK_ACCESS_FS_MAKE_SYM,
                sandbox_linux.LANDLOCK_ACCESS_FS_REFER):
        assert not (masked & bit), bit
    # File-only bits survive the mask.
    assert masked & sandbox_linux.LANDLOCK_ACCESS_FS_WRITE_FILE
    assert masked & sandbox_linux.LANDLOCK_ACCESS_FS_READ_FILE
    # Directories keep every bit.
    assert sandbox_linux._mask_directory_only(fs, is_dir=True) == fs


# Finding 2: managed/trusted policy ceiling enforced at OS execution time.

def test_effective_sandbox_mode_honors_managed_ceiling(monkeypatch):
    from pedacito import team_policy
    monkeypatch.setattr(team_policy, "load_managed_policy",
                        lambda: {"sandbox_mode": "read-only"})
    cfg = Config()
    cfg.sandbox_mode = "workspace-write"
    assert sandbox.effective_sandbox_mode(cfg) == "read-only"
    # A managed read-only ceiling overrides even `sandbox = false`.
    cfg.sandbox = False
    assert sandbox.effective_sandbox_mode(cfg) == "read-only"


def test_wrap_enforces_managed_read_only_ceiling(monkeypatch, tmp_path):
    from pedacito import team_policy
    monkeypatch.setattr(team_policy, "load_managed_policy",
                        lambda: {"sandbox_mode": "read-only"})
    monkeypatch.setattr(sandbox, "backend_name", lambda: "bwrap")
    monkeypatch.setattr(sandbox, "_probe", lambda b, n: (True, ""))
    cfg = Config()
    cfg.sandbox_mode = "workspace-write"
    argv, _note = sandbox.wrap(["echo", "hi"], cfg, tmp_path)
    root = str(Path(tmp_path).resolve())
    i = argv.index(root)
    # read-only (from the managed ceiling) mounts the project read-only.
    assert argv[i - 1] == "--ro-bind"


# Finding 3: `policy_active` activates for a read-only sandbox.

def test_policy_active_for_read_only_sandbox():
    from pedacito import policy
    cfg = Config()
    cfg.sandbox_mode = "read-only"
    assert policy.policy_active(cfg) is True
    d = policy.enforce(cfg, "write", "a.py")
    assert d is not None
    assert d.decision == "deny" and d.matched_rule == "sandbox_mode:read-only"


# Finding 4 (autofix): omit cwd from writable_dirs in read-only mode.

def test_autofix_omits_cwd_writable_dirs_when_read_only(monkeypatch, tmp_path):
    from pedacito import autofix
    seen = {}

    def fake_proc_run(command, *, cwd, **kw):
        seen["writable_dirs"] = kw.get("writable_dirs")
        seen["sandbox_mode"] = kw.get("sandbox_mode")
        return 0, "ok", "", 0.0

    monkeypatch.setattr(autofix.sandbox, "wrap", lambda a, c, r: (a, ""))
    monkeypatch.setattr(autofix.sandbox, "windows_sandbox_active",
                        lambda c, root=None: False)
    monkeypatch.setattr(autofix.sandbox, "effective_sandbox_mode",
                        lambda c, root=None: "read-only")
    monkeypatch.setattr(autofix.proc, "run", fake_proc_run)
    rc, out, stopped = autofix._run(["echo"], cwd=tmp_path, cfg=Config(),
                                    child_env={}, bin_dirs=(), deadline=1e9)
    assert stopped == ""
    assert seen["sandbox_mode"] == "read-only"
    assert seen["writable_dirs"] == ()


# Finding 5: seatbelt read-only denies the project after the allow.

def test_seatbelt_read_only_denies_project_after_allow(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / ".git").mkdir()
    prof = sandbox.seatbelt_profile(root, False, [], mode="read-only")
    canon = sandbox._sbpl(sandbox._seatbelt_canonical(root))
    deny_root = f"(deny file-write* (subpath {canon}))"
    assert deny_root in prof
    assert prof.index("(allow file-write*") < prof.index(deny_root)
    # GUARDED rules use the canonical path too.
    canon_git = sandbox._sbpl(sandbox._seatbelt_canonical(root / ".git"))
    assert f"(deny file-write* (subpath {canon_git}))" in prof


# Finding 6: Landlock status reports network filtering honestly by ABI.

def test_status_landlock_network_honesty(monkeypatch):
    monkeypatch.setattr(sandbox, "backend_name", lambda: "landlock")
    cfg = Config()
    monkeypatch.setattr(sandbox_linux, "landlock_abi_version", lambda: 3)
    _state, detail = sandbox.status(cfg)
    assert "network not blocked (Landlock ABI < 4)" in detail
    monkeypatch.setattr(sandbox_linux, "landlock_abi_version", lambda: 4)
    _state, detail = sandbox.status(cfg)
    assert "TCP blocked (ABI v4+; UDP/non-TCP not blocked)" in detail
    cfg.sandbox_network = True
    _state, detail = sandbox.status(cfg)
    assert "network on" in detail


# Finding 7: sandbox_linux argv parsing fails closed.

def test_parse_argv_fails_closed():
    with pytest.raises(SystemExit):
        sandbox_linux._parse_argv(["--bogus", "--mode", "read-only", "--", "x"])
    with pytest.raises(SystemExit):
        sandbox_linux._parse_argv(["--mode"])            # missing value
    with pytest.raises(SystemExit):
        sandbox_linux._parse_argv(["unexpected"])        # bare positional
    # `--mode` is now required: omitted -> None (main() fails closed).
    parsed = sandbox_linux._parse_argv(["--root", "/", "--", "x"])
    assert parsed.mode is None


# Finding 8: packed 12-byte `landlock_path_beneath_attr` without `reserved`.

def test_landlock_path_beneath_attr_is_packed_12_bytes():
    fields = [f[0] for f in sandbox_linux._LandlockPathBeneathAttr._fields_]
    assert fields == ["allowed_access", "parent_fd"]
    assert ctypes.sizeof(sandbox_linux._LandlockPathBeneathAttr) == 12


# Finding 9: safe mode pins the sandbox read-only (cannot be weakened).

def test_safe_mode_pins_sandbox_read_only():
    from pedacito.config import apply_safe_mode
    cfg = Config()
    cfg.sandbox_mode = "off"
    cfg.sandbox = False
    apply_safe_mode(cfg)
    assert cfg.sandbox is True
    assert cfg.sandbox_mode == "read-only"
    # `sandbox_mode` is part of the forced table, so `--sandbox-mode off` under
    # `--safe-mode` is re-pinned to read-only.
    from pedacito.config.schema import _SAFE_MODE_FORCED
    forced = dict(_SAFE_MODE_FORCED)
    assert forced["sandbox"] is True
    assert forced["sandbox_mode"] == "read-only"


def test_seatbelt_loopback_bind_for_dev_servers_keeps_outbound_denied(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    ww = sandbox.seatbelt_profile(
        root, False, [], mode="workspace-write", allow_loopback_bind=True)
    assert "(deny network*)" in ww
    assert '(allow network-bind (local ip "localhost:*"))' in ww
    assert '(allow network-inbound (local ip "localhost:*"))' in ww
    assert "network-outbound" not in ww
    # read-only never opens loopback bind
    ro = sandbox.seatbelt_profile(
        root, False, [], mode="read-only", allow_loopback_bind=True)
    assert "network-bind" not in ro
    assert "network-inbound" not in ro

def test_seatbelt_allow_loopback_grants_only_localhost(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    ww = sandbox.seatbelt_profile(
        root, False, [], mode="workspace-write", allow_loopback=True)
    assert "(deny network*)" in ww
    assert '(allow network-outbound (remote tcp "localhost:*"))' in ww
    assert '(allow network-bind (local ip "localhost:*"))' in ww
    assert '(allow network-inbound (local ip "localhost:*"))' in ww
    assert "(allow network*)" not in ww
    # read-only still denies all loopback access
    ro = sandbox.seatbelt_profile(
        root, False, [], mode="read-only", allow_loopback=True)
    assert "(deny network*)" in ro
    assert "network-bind" not in ro
    assert "network-inbound" not in ro
    assert "network-outbound" not in ro
    # sandbox_network=True removes the deny entirely (explicit opt-in)
    net_on = sandbox.seatbelt_profile(
        root, True, [], mode="workspace-write", allow_loopback=True)
    assert "(deny network*)" not in net_on


def test_wrap_landlock_loopback_only_flag_respects_mode_and_network(
        tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox, "backend_name", lambda: "landlock")
    monkeypatch.setattr(sandbox, "_probe", lambda b, n: (True, ""))
    cfg = Config()
    cfg.sandbox_mode = "workspace-write"
    cfg.sandbox_network = False
    wrapped, _note = sandbox.wrap(
        ["echo", "hi"], cfg, tmp_path, allow_loopback=True)
    assert "--loopback-only" in wrapped
    # Explicit sandbox_network=true is already unrestricted; no loopback flag.
    cfg.sandbox_network = True
    wrapped_net, _note = sandbox.wrap(
        ["echo", "hi"], cfg, tmp_path, allow_loopback=True)
    assert "--loopback-only" not in wrapped_net
    assert "--network" in wrapped_net
    # read-only never grants loopback even when the caller asks for it.
    cfg.sandbox_network = False
    cfg.sandbox_mode = "read-only"
    ro, _note = sandbox.wrap(
        ["echo", "hi"], cfg, tmp_path, allow_loopback=True)
    assert "--loopback-only" not in ro


def test_loopback_only_netns_helper_is_fail_closed_on_non_linux(monkeypatch):
    monkeypatch.setattr(sandbox_linux.sys, "platform", "darwin")
    assert sandbox_linux._enter_loopback_netns() is False


@pytest.mark.skipif(not sys.platform.startswith("linux"),
                    reason="Linux kernel sandbox loopback integration")
def test_workspace_write_loopback_bind_succeeds_and_external_stays_denied(
        tmp_path, iso_home):
    sandbox.reset_linux_probe()
    sandbox._probe_cache.clear()
    backend = sandbox.backend_name()
    if not backend:
        pytest.skip("no Linux sandbox backend is available here")
    root = tmp_path / "proj"
    root.mkdir()
    code = r"""
import errno, json, socket
out = {}
srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
srv.bind(("127.0.0.1", 0))
srv.listen(1)
out["bound"] = True
port = srv.getsockname()[1]
cli = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
cli.settimeout(3)
cli.connect(("127.0.0.1", port))
conn, _ = srv.accept()
cli.sendall(b"x")
out["loopback_ok"] = conn.recv(1) == b"x"
cli.close(); conn.close(); srv.close()
try:
    ext = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    ext.settimeout(1)
    ext.connect(("192.0.2.1", 9))
    out["external_errno"] = 0
except OSError as exc:
    out["external_errno"] = int(exc.errno or 0)
finally:
    try:
        ext.close()
    except Exception:
        pass
print(json.dumps(out))
"""
    cfg = Config()
    cfg.sandbox = True
    cfg.sandbox_mode = "workspace-write"
    cfg.sandbox_network = False
    argv, _note = sandbox.wrap(
        [sys.executable, "-c", code], cfg, root, allow_loopback=True)
    done = subprocess.run(
        argv, cwd=str(root), capture_output=True, text=True,
        encoding="utf-8", timeout=30)
    assert done.returncode == 0, (done.stderr, argv[:8])
    data = json.loads(done.stdout.strip().splitlines()[-1])
    assert data["bound"] is True and data["loopback_ok"] is True
    assert data["external_errno"] in (
        errno.ENETUNREACH, errno.EHOSTUNREACH, errno.EACCES, errno.EPERM), data


def test_strict_confinement_remains_fail_closed_with_loopback_defaults():
    from pedacito import confinement
    cfg = Config()
    cfg.sandbox_network = True
    assert "sandbox_network=true" in confinement.strict_config_refusal(cfg)
    cfg.sandbox_network = False
    assert confinement.strict_config_refusal(cfg) == ""
    monkeypatch = pytest.MonkeyPatch()
    try:
        monkeypatch.setattr(sandbox, "backend_name", lambda: "bwrap")
        ro = sandbox._prefix(
            "bwrap", Path("/proj"), False, [], mode="read-only",
            allow_loopback=True)
        assert "--unshare-net" in ro
    finally:
        monkeypatch.undo()

@pytest.mark.skipif(not sys.platform.startswith("linux"),
                    reason="Linux Landlock/protect-config integration")
def test_protect_config_child_loopback_keeps_config_protected(
        tmp_path, iso_home):
    if sandbox_linux.landlock_abi_version() < 1:
        pytest.skip("Landlock is unavailable on this kernel")
    repo_root = Path(__file__).resolve().parents[1]
    env = dict(os.environ)
    env["PYTHONPATH"] = str(repo_root) + os.pathsep + env.get("PYTHONPATH", "")
    probe = subprocess.run(
        [sys.executable, "-c",
         "from pedacito import sandbox_linux; "
         "raise SystemExit("
         "0 if sandbox_linux._enter_loopback_netns() else 1)"],
        cwd=str(repo_root), env=env, capture_output=True, timeout=15)
    if probe.returncode != 0:
        pytest.skip("unprivileged user+net namespaces are unavailable here; "
                    "Landlock keeps full TCP denial (fail-closed)")
    case = tmp_path / "case"
    proj = case / "proj"
    proj.mkdir(parents=True)
    protected = case / "protected"
    protected.mkdir()
    cfg_file = protected / "config.toml"
    cfg_file.write_text("secret = 'protected'\n", encoding="utf-8")
    inner_code = (
        "import json, os\n"
        "out = {}\n"
        "try:\n"
        f"    open({str(cfg_file)!r}).read()\n"
        "    out['config_blocked'] = False\n"
        "except OSError:\n"
        "    out['config_blocked'] = True\n"
        "import socket\n"
        "s = socket.socket(); s.bind(('127.0.0.1', 0)); s.listen(1)\n"
        "c = socket.socket(); c.settimeout(2); c.connect(s.getsockname())\n"
        "out['loopback_ok'] = True\n"
        "try:\n"
        "    o = socket.socket(); o.settimeout(1); o.connect(('192.0.2.1', 9))\n"
        "    out['external_ok'] = True\n"
        "except OSError:\n"
        "    out['external_ok'] = False\n"
        "print(json.dumps(out))\n"
    )
    inner_literal = repr(inner_code)
    protected_literal = repr(str(protected))
    proj_literal = repr(str(proj))
    script = (
        "import json, os, subprocess, sys\n"
        "from pathlib import Path\n"
        "from pedacito import isolation, sandbox\n"
        "from pedacito.config import Config\n"
        f"isolation.activate_protect_config([{protected_literal}], "
        f"apply_os=True, write_roots=({proj_literal},), backend='landlock')\n"
        "try:\n"
        "    cfg = Config()\n"
        "    cfg.sandbox = True\n"
        "    cfg.sandbox_mode = 'workspace-write'\n"
        "    cfg.sandbox_network = False\n"
        f"    inner = {inner_literal}\n"
        "    argv, _note = sandbox.wrap(\n"
        "        [sys.executable, '-c', inner], cfg, "
        f"Path({proj_literal}), allow_loopback=True)\n"
        "    done = subprocess.run(\n"
        "        argv, capture_output=True, text=True, "
        "encoding='utf-8', timeout=20)\n"
        "    print(done.stdout.strip())\n"
        "    if done.returncode != 0:\n"
        "        print(done.stderr, file=sys.stderr)\n"
        "        sys.exit(done.returncode)\n"
        "finally:\n"
        "    isolation.reset_protect_config()\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", script], cwd=str(repo_root), env=env,
        capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert done.returncode == 0, (done.stdout, done.stderr)
    data = json.loads(done.stdout.strip().splitlines()[-1])
    assert data["config_blocked"] is True
    assert data["loopback_ok"] is True
    assert data["external_ok"] is False


def test_protect_config_userns_helper_noop_off_linux(monkeypatch):
    from pedacito import isolation
    monkeypatch.setattr(isolation, "_is_linux", lambda: False)
    isolation._start_userns_map_helper()
    assert isolation._userns_map_helper_name() == ""

