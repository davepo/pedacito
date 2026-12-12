"""WP-8502a: dynamic OS sandbox bind-mounts & loopback port scoping.

`sandbox.wrap(...)` gains two keyword-only scoped grants -- `extra_rw_paths`
(extra read-write bind-mounts) and `allowed_loopback_ports` (the exact loopback
TCP ports a `CAT_LOCAL_SERVICE` command may reach). Both are strictly validated
and applied per-backend with honest fallbacks. The mocked tests run on every
platform; the Linux-only smoke check skips cleanly when no backend is usable.
"""

from __future__ import annotations

import ctypes
import os
import sys
import tempfile
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import sandbox, sandbox_linux, sandbox_win  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.sandbox import SandboxRefused  # noqa: E402


# --------------------------------------------------------------------------- #
# loopback port sanitization                                                   #
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("bad", [0, -1, 70000, True, False, "13305", 13305.0])
def test_sanitize_loopback_ports_rejects_invalid(bad):
    with pytest.raises(SandboxRefused):
        sandbox._sanitize_loopback_ports((bad,))


def test_sanitize_loopback_ports_dedupes_and_sorts():
    assert sandbox._sanitize_loopback_ports(
        (13305, 80, 13305, 443, 1, 65535)) == (1, 80, 443, 13305, 65535)
    assert sandbox._sanitize_loopback_ports(()) == ()
    assert sandbox._sanitize_loopback_ports(None) == ()
    assert sandbox._sanitize_loopback_ports(13305) == (13305,)


# --------------------------------------------------------------------------- #
# dynamic rw path sanitization                                                 #
# --------------------------------------------------------------------------- #

def test_sanitize_dynamic_rw_paths_skips_empty_and_nonexistent(tmp_path,
                                                               monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    approved = tmp_path / "approved"
    approved.mkdir()
    missing = tmp_path / "missing"
    paths = sandbox._sanitize_dynamic_rw_paths(
        [approved, missing, "", None, "   "])
    assert paths == [approved.resolve()]


def test_sanitize_dynamic_rw_paths_refuses_broad_and_denylisted(tmp_path,
                                                                monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    (home / ".ssh").mkdir(parents=True)
    (home / ".bashrc").write_text("x", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    for bad in ["/", "~", "~/.ssh", "~/.bashrc"]:
        with pytest.raises(SandboxRefused):
            sandbox._sanitize_dynamic_rw_paths([bad])


@pytest.mark.skipif(os.name == "nt", reason="POSIX system paths")
def test_sanitize_dynamic_rw_paths_refuses_system_paths(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    for bad in ["/etc/sudoers", "/usr", "/bin", "/sbin"]:
        with pytest.raises(SandboxRefused):
            sandbox._sanitize_dynamic_rw_paths([bad])


def test_sanitize_dynamic_rw_paths_refuses_private_etc_alias(tmp_path,
                                                             monkeypatch):
    # On macOS `/etc` resolves to `/private/etc`; the `/private/etc/...`
    # spelling must raise `SandboxRefused` on every platform (defense-in-depth
    # even when `security` cannot be imported).
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    for bad in (
        "/private/etc/sudoers",
        "/private/etc/sudoers.d/local",
        "/private/etc/passwd",
        "/private/etc/cron.d/evil",
    ):
        with pytest.raises(SandboxRefused):
            sandbox._sanitize_dynamic_rw_paths([bad])


def test_dynamic_sandbox_scope_dataclass():
    scope = sandbox.DynamicSandboxScope(
        extra_rw_paths=(Path("/a"),), allowed_loopback_ports=(13305,))
    assert scope.extra_rw_paths == (Path("/a"),)
    assert scope.allowed_loopback_ports == (13305,)
    empty = sandbox.DynamicSandboxScope()
    assert empty.extra_rw_paths == ()
    assert empty.allowed_loopback_ports == ()


# --------------------------------------------------------------------------- #
# wrap() helpers (mock backends)                                              #
# --------------------------------------------------------------------------- #

def _mock_bwrap(monkeypatch, abi=4):
    monkeypatch.setattr(sandbox, "backend_name", lambda: "bwrap")
    monkeypatch.setattr(sandbox, "_probe", lambda b, n: (True, ""))
    monkeypatch.setattr(sandbox, "_landlock_abi", lambda: abi)


# --------------------------------------------------------------------------- #
# extra_rw_paths across backends                                              #
# --------------------------------------------------------------------------- #

def test_wrap_extra_rw_paths_bwrap_mounts_only_approved(tmp_path, monkeypatch):
    _mock_bwrap(monkeypatch)
    proj = tmp_path / "proj"
    proj.mkdir()
    approved = tmp_path / "approved"
    approved.mkdir()
    sibling = tmp_path / "sibling"
    sibling.mkdir()
    (proj / ".git").mkdir()
    cfg = Config()

    argv, _note = sandbox.wrap(
        ["echo", "hi"], cfg, proj, extra_rw_paths=[approved])

    approved_s = str(approved.resolve())
    sibling_s = str(sibling.resolve())
    assert approved_s in argv
    assert sibling_s not in argv
    i = argv.index(approved_s)
    assert argv[i - 1] == "--bind"
    # GUARDED still applied AFTER the dynamic mount (last-rule-wins).
    guarded_s = str((Path(proj).resolve()) / ".git")
    assert guarded_s in argv
    assert argv.index(guarded_s) > i


def test_wrap_extra_rw_paths_bwrap_secrets_still_after(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    _mock_bwrap(monkeypatch)
    proj = tmp_path / "proj"
    proj.mkdir()
    approved = tmp_path / "approved"
    approved.mkdir()
    cfg = Config()

    argv, _note = sandbox.wrap(
        ["echo", "hi"], cfg, proj, extra_rw_paths=[approved])

    i = argv.index(str(approved.resolve()))
    ssh_s = str((home / ".ssh").resolve())
    assert ssh_s in argv
    assert argv.index(ssh_s) > i            # secret masking wins


def test_wrap_extra_rw_paths_read_only_omitted(tmp_path, monkeypatch):
    _mock_bwrap(monkeypatch)
    proj = tmp_path / "proj"
    proj.mkdir()
    approved = tmp_path / "approved"
    approved.mkdir()
    cfg = Config()
    cfg.sandbox_mode = "read-only"

    argv, _note = sandbox.wrap(
        ["echo", "hi"], cfg, proj, extra_rw_paths=[approved])

    assert str(approved.resolve()) not in argv
    i = argv.index(str(Path(proj).resolve()))
    assert argv[i - 1] == "--ro-bind"       # project mounted read-only


def test_wrap_extra_rw_paths_landlock(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox, "backend_name", lambda: "landlock")
    proj = tmp_path / "proj"
    proj.mkdir()
    approved = tmp_path / "approved"
    approved.mkdir()
    cfg = Config()

    argv, _note = sandbox.wrap(
        ["echo", "hi"], cfg, proj, extra_rw_paths=[approved])

    assert argv[0] == sys.executable
    assert argv[1:3] == ["-m", "pedacito.sandbox_linux"]
    assert "--rw" in argv
    assert str(approved.resolve()) in argv


def test_wrap_extra_rw_paths_seatbelt(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox, "backend_name", lambda: "seatbelt")
    monkeypatch.setattr(sandbox, "_probe", lambda b, n: (True, ""))
    proj = tmp_path / "proj"
    proj.mkdir()
    approved = tmp_path / "approved"
    approved.mkdir()
    cfg = Config()

    argv, _note = sandbox.wrap(
        ["echo", "hi"], cfg, proj, extra_rw_paths=[approved])

    profile = argv[2]                      # sandbox-exec -p <profile> --
    canon = sandbox._sbpl(sandbox._seatbelt_canonical(approved.resolve()))
    assert f"(subpath {canon})" in profile


# --------------------------------------------------------------------------- #
# allowed_loopback_ports across backends                                      #
# --------------------------------------------------------------------------- #

def test_wrap_loopback_ports_bwrap_abi4_chains(tmp_path, monkeypatch):
    _mock_bwrap(monkeypatch, abi=4)
    proj = tmp_path / "proj"
    proj.mkdir()
    cfg = Config()

    argv, note = sandbox.wrap(
        ["curl", "localhost:13305"], cfg, proj,
        allowed_loopback_ports=(13305,))

    assert "--unshare-net" not in argv      # no full network namespace
    assert "--net-only" in argv
    assert "--allow-tcp-port" in argv
    assert "13305" in argv
    assert sys.executable in argv           # bwrap wraps sandbox_linux
    assert argv[-3:] == ["--", "curl", "localhost:13305"]
    # Honest disclosure: Landlock filters TCP by port number only, so the
    # approved ports are reachable on ANY destination IP (not just loopback),
    # and UDP/non-TCP is never filtered.
    assert "Landlock" in note
    assert "13305" in note
    assert "not just loopback" in note
    assert "UDP/non-TCP" in note


def test_wrap_loopback_ports_bwrap_abi3_fallback(tmp_path, monkeypatch):
    _mock_bwrap(monkeypatch, abi=3)
    proj = tmp_path / "proj"
    proj.mkdir()
    cfg = Config()

    argv, note = sandbox.wrap(
        ["curl", "localhost:13305"], cfg, proj,
        allowed_loopback_ports=(13305,))

    assert "--unshare-net" not in argv
    assert "--net-only" not in argv         # no Landlock chain
    assert argv[-2:] == ["curl", "localhost:13305"]
    assert "13305" in note
    # Honest disclosure: omitting --unshare-net opens the FULL host network, so
    # the note must say outbound network is unrestricted (never loopback-only).
    assert "outbound network unrestricted" in note
    assert "filesystem and secret isolation remain active" in note
    assert "host loopback fallback" not in note


def test_wrap_loopback_ports_bwrap_abi3_strict_refuses(tmp_path, monkeypatch):
    _mock_bwrap(monkeypatch, abi=3)
    proj = tmp_path / "proj"
    proj.mkdir()
    cfg = Config()
    cfg.sandbox_strict = True

    with pytest.raises(SandboxRefused):
        sandbox.wrap(["curl", "localhost:13305"], cfg, proj,
                     allowed_loopback_ports=(13305,))


def test_wrap_loopback_ports_landlock(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox, "backend_name", lambda: "landlock")
    proj = tmp_path / "proj"
    proj.mkdir()
    cfg = Config()

    argv, note = sandbox.wrap(
        ["curl", "localhost:13305"], cfg, proj,
        allowed_loopback_ports=(13305,))

    assert "--allow-tcp-port" in argv
    assert "13305" in argv
    assert argv[-2:] == ["curl", "localhost:13305"]
    assert "13305" in note


def test_wrap_loopback_ports_seatbelt(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox, "backend_name", lambda: "seatbelt")
    monkeypatch.setattr(sandbox, "_probe", lambda b, n: (True, ""))
    proj = tmp_path / "proj"
    proj.mkdir()
    cfg = Config()

    argv, _note = sandbox.wrap(
        ["curl", "localhost:13305"], cfg, proj,
        allowed_loopback_ports=(13305,))

    profile = argv[2]
    assert "(deny network*)" in profile
    assert '(allow network-outbound (remote tcp "localhost:13305"))' in profile
    assert "(allow network*)" not in profile   # never re-open broadly
    assert profile.index("(deny network*)") < profile.index(
        '(allow network-outbound (remote tcp "localhost:13305"))')


def test_wrap_loopback_ports_win_restricted_note(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox, "backend_name", lambda: "win_restricted")
    proj = tmp_path / "proj"
    proj.mkdir()
    approved = tmp_path / "approved"
    approved.mkdir()
    cfg = Config()

    argv, note = sandbox.wrap(
        ["echo", "hi"], cfg, proj,
        extra_rw_paths=[approved], allowed_loopback_ports=(13305,))

    assert argv == ["echo", "hi"]           # no argv prefix on Windows
    assert "win_restricted" in note
    assert "AppContainer" in note
    assert "13305" in note
    assert str(approved.resolve()) in note


# --------------------------------------------------------------------------- #
# Landlock net-port struct + syscall                                          #
# --------------------------------------------------------------------------- #

def test_landlock_net_port_attr_layout():
    fields = [f[0] for f in sandbox_linux._LandlockNetPortAttr._fields_]
    assert fields == ["allowed_access", "port"]
    assert ctypes.sizeof(sandbox_linux._LandlockNetPortAttr) == 16
    # Standard alignment (NOT packed), matching `linux/landlock.h`.
    assert not getattr(sandbox_linux._LandlockNetPortAttr, "_pack_", 0)


def test_add_net_port_rule_invokes_landlock_add_rule(monkeypatch):
    captured = {}
    monkeypatch.setattr(sandbox_linux, "sys",
                        types.SimpleNamespace(platform="linux"))
    monkeypatch.setattr(sandbox_linux, "_sc", lambda name: 445)

    def fake_syscall(number, *args):
        captured["number"] = number
        captured["args"] = args
        attr = sandbox_linux._LandlockNetPortAttr.from_address(args[2].value)
        captured["allowed_access"] = attr.allowed_access
        captured["port"] = attr.port
        return 0

    monkeypatch.setattr(sandbox_linux, "_syscall", fake_syscall)
    rc = sandbox_linux._add_net_port_rule(
        7, 13305, sandbox_linux.LANDLOCK_ACCESS_NET_CONNECT_TCP)

    assert rc == 0
    assert captured["number"] == 445
    assert captured["args"][0].value == 7                       # ruleset fd
    assert captured["args"][1].value == sandbox_linux.LANDLOCK_RULE_NET_PORT
    assert captured["allowed_access"] == \
        sandbox_linux.LANDLOCK_ACCESS_NET_CONNECT_TCP
    assert captured["port"] == 13305
    assert captured["args"][3].value == 0


def test_build_wrapper_argv_net_only():
    argv = sandbox_linux.build_wrapper_argv(
        ["curl", "localhost:13305"], root=Path("/proj"), mode="workspace-write",
        extra_rw=[], guarded=(), network=False,
        allowed_loopback_ports=(13305,), net_only=True)
    assert argv[0] == sys.executable
    assert argv[1:3] == ["-m", "pedacito.sandbox_linux"]
    assert argv[3] == "--net-only"
    assert argv[4:6] == ["--allow-tcp-port", "13305"]
    assert argv[-3:] == ["--", "curl", "localhost:13305"]
    # net_only never emits filesystem flags
    assert "--mode" not in argv and "--root" not in argv


def test_parse_argv_loopback_flags():
    parsed = sandbox_linux._parse_argv(
        ["--net-only", "--allow-tcp-port", "13305", "--", "echo", "hi"])
    assert parsed.net_only is True
    assert parsed.allowed_ports == [13305]
    assert parsed.target == ["echo", "hi"]


def test_parse_argv_rejects_invalid_port():
    with pytest.raises(SystemExit):
        sandbox_linux._parse_argv(
            ["--net-only", "--allow-tcp-port", "70000", "--", "x"])
    with pytest.raises(SystemExit):
        sandbox_linux._parse_argv(
            ["--net-only", "--allow-tcp-port", "abc", "--", "x"])


# --------------------------------------------------------------------------- #
# Windows run_sandboxed dynamic kwargs                                        #
# --------------------------------------------------------------------------- #

def test_run_sandboxed_accepts_dynamic_kwargs_non_windows():
    if os.name == "nt":
        pytest.skip("runs the non-Windows branch")
    rc, out, err, elapsed = sandbox_win.run_sandboxed(
        ["echo"], cwd=Path(tempfile.mkdtemp()), env={},
        extra_rw_paths=(Path("/x"),), allowed_loopback_ports=(13305,))
    assert rc is None and "not Windows" in err


def test_sanitize_ports_defensive():
    assert sandbox_win._sanitize_ports(
        (13305, True, 0, -1, 70000, "x", 80, 13305)) == (80, 13305)
    assert sandbox_win._sanitize_ports(None) == ()


# --------------------------------------------------------------------------- #
# live Linux smoke check                                                      #
# --------------------------------------------------------------------------- #

@pytest.mark.skipif(not sys.platform.startswith("linux"),
                    reason="Linux-only live smoke check")
def test_wrap_live_returns_executable_argv(tmp_path):
    cfg = Config()
    state, _detail = sandbox.status(cfg, root=tmp_path)
    if state != "active":
        pytest.skip("no working sandbox backend on this machine")
    argv, _note = sandbox.wrap(["true"], cfg, tmp_path)
    assert argv and isinstance(argv[0], str)
    assert argv[-1] == "true"
