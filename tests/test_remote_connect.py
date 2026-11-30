"""WP-5204: the SSH-tunnel client (`pdc connect user@host:/project`) — offline.

Covers strict target validation (SSH option-injection is impossible), the
argv-only ssh tunnel construction, and the `--dry-run` / teardown behaviour,
all without a real ssh server.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import remote_connect as rc  # noqa: E402


# --- target parsing ------------------------------------------------------------

def test_parse_target_valid_forms():
    assert rc.parse_target("dev@host:/home/dev/app") == {
        "user": "dev", "host": "host", "path": "/home/dev/app"}
    assert rc.parse_target("dev@host") == {"user": "dev", "host": "host",
                                           "path": ""}
    assert rc.parse_target("user.name-1@my-box.local:/proj") == {
        "user": "user.name-1", "host": "my-box.local", "path": "/proj"}


def test_parse_target_rejects_option_injection():
    # Leading `-` anywhere in the ssh target is refused.
    assert rc.parse_target("-oProxyCommand=sh@host:/p") is None
    assert rc.parse_target("dev@-oProxyCommand=sh:/p") is None
    assert rc.parse_target("dev@host:-evil") is None
    assert rc.parse_target("-") is None
    assert rc.parse_target("") is None


def test_parse_target_rejects_malformed():
    assert rc.parse_target("no-at-sign") is None
    assert rc.parse_target("a@b@c:/p") is None
    assert rc.parse_target("dev@host:/p with space") is None
    # A bare `:port` is not a project path.
    assert rc.parse_target("dev@host:8756") is None
    # Spaces / control characters are refused.
    assert rc.parse_target("dev@ho st:/p") is None


def test_parse_target_accepts_bracketed_ipv6():
    assert rc.parse_target("dev@[::1]:/proj") == {
        "user": "dev", "host": "[::1]", "path": "/proj"}


# --- ssh argv ------------------------------------------------------------------

def test_build_ssh_argv_is_argv_only():
    argv = rc.build_ssh_argv("dev", "host", 12345, 8756, ssh="/usr/bin/ssh")
    assert argv == ["/usr/bin/ssh", "-N", "-L",
                    "127.0.0.1:12345:127.0.0.1:8756", "dev@host"]
    # Never a shell string, and every element is a plain argv token.
    assert all(isinstance(a, str) and (";" not in a and "&&" not in a and "|" not in a)
               for a in argv)


# --- connect: dry-run and invalid target ---------------------------------------

def test_connect_dry_run_prints_command(capsys, monkeypatch):
    monkeypatch.setattr(rc.shutil, "which", lambda name: "/usr/bin/ssh")
    monkeypatch.setattr(rc.proc_mod, "allocate_loopback_ports",
                        lambda n=1: [12345])
    assert rc.connect("dev@host:/proj", dry_run=True) == 0
    out = capsys.readouterr().out
    assert "Would run:" in out
    assert "/usr/bin/ssh -N -L 127.0.0.1:12345:127.0.0.1:8756 dev@host" in out
    assert "http://127.0.0.1:12345/" in out


def test_connect_invalid_target_exits_2(capsys):
    assert rc.connect("-oProxyCommand=x", dry_run=True) == 2
    assert "invalid target" in capsys.readouterr().err


def test_connect_missing_ssh_exits_2(capsys, monkeypatch):
    monkeypatch.setattr(rc.shutil, "which", lambda name: None)
    assert rc.connect("dev@host:/proj", dry_run=True) == 2
    assert "ssh not found" in capsys.readouterr().err


def test_connect_uses_explicit_local_port(monkeypatch):
    monkeypatch.setattr(rc.shutil, "which", lambda name: "/usr/bin/ssh")
    called = {}

    def fake_spawn(argv, cwd):
        called["argv"] = argv
        class P:
            def wait(self, *a): return 0
            def kill(self): pass
        return P()

    monkeypatch.setattr(rc.proc_mod, "spawn", fake_spawn)
    monkeypatch.setattr(rc.proc_mod, "terminate", lambda p: None)
    monkeypatch.setattr(rc.webbrowser, "open", lambda url: None)
    assert rc.connect("dev@host:/proj", port=9000, local_port=4444,
                      browser=False) == 0
    assert called["argv"] == ["/usr/bin/ssh", "-N", "-L",
                              "127.0.0.1:4444:127.0.0.1:9000", "dev@host"]
