"""SSH-tunnel client for the secure remote workspace (WP-5204).

    pdc connect user@host:/project [--port N] [--local-port N] [--browser] [--dry-run]

Spawns an argv-only ``ssh -N -L 127.0.0.1:<local>:127.0.0.1:<remote>
<user@host>`` tunnel (``shell=False``) to the remote Pedacito workspace, opens
the local browser/desktop at the tunneled loopback port, and tears the SSH
child down cleanly on exit.

Host/user/path validation is strict and forbids leading ``-`` characters, so
an SSH option-injection payload (``-oProxyCommand=...``) can never be smuggled
through the target string into the ssh argv.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import shutil
import sys
import webbrowser
from pathlib import Path
from urllib import error as urlerror
from urllib import request as urlrequest

from . import proc as proc_mod

__all__ = [
    "DEFAULT_REMOTE_PORT",
    "DEFAULT_REMOTE_URL",
    "POSIX_ONLY_SSH_FLAGS",
    "parse_target",
    "build_ssh_argv",
    "is_portable_ssh_argv",
    "default_remote_url",
    "remote_request",
    "connect",
    "ConnectError",
]

DEFAULT_REMOTE_PORT = 8756
DEFAULT_REMOTE_URL = "http://127.0.0.1:8756"

# OpenSSH flags that only exist on POSIX builds; Windows OpenSSH rejects them
# (or mis-parses them). They are never emitted by `build_ssh_argv`.
POSIX_ONLY_SSH_FLAGS = ("ControlMaster", "ControlPath", "ControlPersist")

_USER_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_HOST_RE = re.compile(r"^[A-Za-z0-9_.-]+$")


class ConnectError(RuntimeError):
    """An invalid target / missing ssh / failed tunnel, reported as exit 2."""


def _valid_host(host: str) -> bool:
    """A plain hostname, or a bracketed IPv6 literal like ``[fe80::1%eth0]``."""
    h = str(host or "").strip()
    if h.startswith("[") and h.endswith("]"):
        inner = h[1:-1]
        try:
            ipaddress.ip_address(inner.partition("%")[0])
            return True
        except ValueError:
            return False
    return bool(_HOST_RE.fullmatch(h))


def parse_target(spec: str) -> dict | None:
    """Parse ``user@host[:/path]`` into ``{user, host, path}``, or None.

    Rejects anything that could inject an ssh option: an empty/leading-``-``
    whole string, a user or host that starts with ``-``, or a user/host that
    fails the safe character class. The optional path must be absolute
    (``/...``), so it can never be parsed as an ``-o`` flag either.
    """
    spec = str(spec or "").strip()
    if not spec or spec.startswith("-"):
        return None
    if "@" not in spec or spec.count("@") != 1:
        return None
    user, rest = spec.split("@", 1)
    if not user or user.startswith("-") or not _USER_RE.fullmatch(user):
        return None
    host = rest
    path = ""
    if rest.startswith("["):
        # Bracketed IPv6 literal, e.g. `[::1]` or `[::1]:/proj`.
        end = rest.find("]")
        if end < 0:
            return None
        host = rest[:end + 1]
        remainder = rest[end + 1:]
        if remainder.startswith(":"):
            path = remainder[1:]
        elif remainder:
            return None
    elif ":" in rest:
        host, _, path = rest.partition(":")
    if not host or host.startswith("-") or not _valid_host(host):
        return None
    if path:
        if not path.startswith("/"):
            return None          # a bare :port is not a project path
        if any(ch.isspace() for ch in path):
            return None
    return {"user": user, "host": host, "path": path}


def build_ssh_argv(user: str, host: str, local_port: int, remote_port: int,
                   *, ssh: str = "ssh") -> list[str]:
    """The exact argv list (``shell=False``) that opens the tunnel.

    Deliberately omits every POSIX-only OpenSSH control flag
    (``ControlMaster``/``ControlPath``/``ControlPersist``) so the same argv is
    portable to Windows OpenSSH, which does not support connection
    multiplexing.
    """
    argv = [ssh, "-N", "-L",
            f"127.0.0.1:{int(local_port)}:127.0.0.1:{int(remote_port)}",
            f"{user}@{host}"]
    return argv


def is_portable_ssh_argv(argv) -> bool:
    """True when `argv` carries no POSIX-only OpenSSH control flag.

    Windows OpenSSH rejects ``ControlMaster``/``ControlPath``/``ControlPersist``,
    so a portable tunnel argv must never contain them -- as a bare flag, an
    ``-oControlMaster=...`` value, or an ``-o``/``ControlMaster=...`` pair.
    """
    tokens = [str(t) for t in (argv or [])]
    for tok in tokens:
        for flag in POSIX_ONLY_SSH_FLAGS:
            if tok == flag or tok.startswith(flag + "="):
                return False
            if tok.startswith("-o") and flag in tok:
                return False
    return True


def default_remote_url() -> str:
    """Base URL for the local remote-workspace management API."""
    return (os.environ.get("PEDACITO_REMOTE_URL") or "").strip() \
        or DEFAULT_REMOTE_URL


def remote_request(base_url: str, method: str, path: str,
                   body: dict | None = None, *, timeout: float = 5.0
                   ) -> tuple[int, dict]:
    """Call a running remote-workspace endpoint; returns ``(status, payload)``.

    Raises :class:`ConnectError` when no server is reachable at `base_url` so
    the CLI can print a clear message and exit 2.
    """
    base = str(base_url or "").strip() or default_remote_url()
    url = base.rstrip("/") + "/" + str(path or "").lstrip("/")
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urlrequest.Request(url, data=data, headers=headers,
                             method=str(method or "GET").upper())
    try:
        with urlrequest.urlopen(req, timeout=timeout) as response:
            raw = response.read()
            status = int(getattr(response, "status", 200) or 200)
    except urlerror.HTTPError as exc:
        status = int(exc.code or 0)
        raw = exc.read() if hasattr(exc, "read") else b""
    except (urlerror.URLError, OSError, TimeoutError) as exc:
        detail = getattr(exc, "reason", None) or exc
        raise ConnectError(
            f"no remote workspace server reachable at {base} ({detail})"
        ) from exc
    try:
        payload = json.loads(raw.decode("utf-8") or "{}") if raw else {}
    except (ValueError, UnicodeDecodeError):
        payload = {"ok": False,
                   "detail": raw.decode("utf-8", errors="replace")[:300]}
    if not isinstance(payload, dict):
        payload = {"ok": False, "detail": str(payload)[:300]}
    return status, payload


def connect(spec: str, *, port: int | None = None,
            local_port: int | None = None, browser: bool = True,
            dry_run: bool = False) -> int:
    """Run the tunnel; returns an exit code."""
    target = parse_target(spec)
    if target is None:
        print(f"connect: invalid target {spec!r} "
              "(expected user@host:/project)", file=sys.stderr)
        return 2
    remote_port = int(port or DEFAULT_REMOTE_PORT)
    ssh = shutil.which("ssh")
    if not ssh:
        print("connect: ssh not found on PATH "
              "(Windows: C:\\Windows\\System32\\OpenSSH\\ssh.exe)", file=sys.stderr)
        return 2
    if local_port:
        local = int(local_port)
    else:
        local = proc_mod.allocate_loopback_ports(1)[0]
    argv = build_ssh_argv(target["user"], target["host"], local, remote_port,
                          ssh=ssh)
    url = f"http://127.0.0.1:{local}/"
    if dry_run:
        print("Would run: " + " ".join(argv))
        print(f"Local URL: {url}")
        if target["path"]:
            print(f"Remote project: {target['path']}")
        return 0
    print(f"Tunnelling {target['user']}@{target['host']}:{remote_port} "
          f"-> 127.0.0.1:{local}", file=sys.stderr)
    if target["path"]:
        print(f"Remote project: {target['path']}", file=sys.stderr)
    try:
        proc = proc_mod.spawn(argv, cwd=Path.cwd())
    except OSError as exc:
        print(f"connect: could not start ssh: {exc}", file=sys.stderr)
        return 2
    print(f"Remote workspace: {url}")
    if browser:
        try:
            webbrowser.open(url)
        except Exception:
            pass
    try:
        proc.wait()
    except KeyboardInterrupt:
        print(file=sys.stderr)
    finally:
        # Clean teardown, including the whole process tree on Windows.
        try:
            proc_mod.terminate(proc)
        except Exception:
            pass
        try:
            proc.wait(timeout=5)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
    return 0
