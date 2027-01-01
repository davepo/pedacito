"""Pure-Python Landlock sandbox (Linux only, stdlib `ctypes`).

This module is the unprivileged Linux fallback for `sandbox.py` when
bubblewrap (`bwrap`) is not installed or cannot start a process here (user
namespaces disabled, nested containers, ...). It applies the same guarantees
via the kernel Landlock LSM:

    * read-only on ``/`` (everything readable/executable, nothing writable);
    * read-write on the project root + `extra_rw` + a private temp directory
      (``workspace-write`` mode), or only on a private temp directory
      (``read-only`` mode);
    * TCP bind/connect are denied when the kernel supports Landlock ABI v4+
      and `network` is False.

Landlock rules are strictly ADDITIVE: granting write access on `root` cannot
be revoked for a subpath later. It therefore cannot enforce the `.git` /
`.pedacito` / project-config read-only overlay or hide secret directories the
way `bwrap` does -- `sandbox.status()` discloses that honestly.

The wrapper is invoked as a FRESH child process:

    `sys.executable -m pedacito.sandbox_linux --mode ... --root ... -- <cmd>`

so `PR_SET_NO_NEW_PRIVS` + `landlock_restrict_self` run in the child before
`os.execvp` -- never via a multithreaded-unsafe `preexec_fn`.

Every `ctypes.CDLL(None)` / `syscall` / `prctl` call is guarded behind
`sys.platform.startswith("linux")`, so importing this module on Windows or
macOS is a safe no-op and `landlock_abi_version()` returns ``0``.
"""

from __future__ import annotations

import ctypes
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from typing import NamedTuple

# --------------------------------------------------------------------------- #
# Landlock constants (linux/landlock.h)                                       #
# --------------------------------------------------------------------------- #

LANDLOCK_CREATE_RULESET_VERSION = 1

LANDLOCK_ACCESS_FS_EXECUTE = 1 << 0
LANDLOCK_ACCESS_FS_WRITE_FILE = 1 << 1
LANDLOCK_ACCESS_FS_READ_FILE = 1 << 2
LANDLOCK_ACCESS_FS_READ_DIR = 1 << 3
LANDLOCK_ACCESS_FS_REMOVE_DIR = 1 << 4
LANDLOCK_ACCESS_FS_REMOVE_FILE = 1 << 5
LANDLOCK_ACCESS_FS_MAKE_CHAR = 1 << 6
LANDLOCK_ACCESS_FS_MAKE_DIR = 1 << 7
LANDLOCK_ACCESS_FS_MAKE_REG = 1 << 8
LANDLOCK_ACCESS_FS_MAKE_SOCK = 1 << 9
LANDLOCK_ACCESS_FS_MAKE_FIFO = 1 << 10
LANDLOCK_ACCESS_FS_MAKE_BLOCK = 1 << 11
LANDLOCK_ACCESS_FS_MAKE_SYM = 1 << 12
LANDLOCK_ACCESS_FS_REFER = 1 << 13        # ABI v2
LANDLOCK_ACCESS_FS_TRUNCATE = 1 << 14     # ABI v3
LANDLOCK_ACCESS_FS_RESOLVE_UNIX = 1 << 16  # ABI v9

LANDLOCK_ACCESS_NET_BIND_TCP = 1 << 0     # ABI v4
LANDLOCK_ACCESS_NET_CONNECT_TCP = 1 << 1  # ABI v4

LANDLOCK_RULE_PATH_BENEATH = 1
LANDLOCK_RULE_NET_PORT = 2

PR_SET_NO_NEW_PRIVS = 38

# Linux unshare(2) flags for the loopback-only network namespace fallback
# used when Landlock (which filters TCP by port, not address) is the active
# backend: a private user+net namespace has only `lo`, and bringing it up
# permits localhost bind/connect while every non-loopback route is absent.
_CLONE_NEWUSER = 0x10000000
_CLONE_NEWNET = 0x40000000
_SIOCGIFFLAGS = 0x8913
_SIOCSIFFLAGS = 0x8914
_IFF_UP = 0x1

# Read / execute are the only rights left on `/` and any read-only path.
_ACCESS_FS_READ = LANDLOCK_ACCESS_FS_READ_FILE | LANDLOCK_ACCESS_FS_READ_DIR
_ACCESS_FS_WRITE = (
    LANDLOCK_ACCESS_FS_WRITE_FILE
    | LANDLOCK_ACCESS_FS_REMOVE_DIR
    | LANDLOCK_ACCESS_FS_REMOVE_FILE
    | LANDLOCK_ACCESS_FS_MAKE_CHAR
    | LANDLOCK_ACCESS_FS_MAKE_DIR
    | LANDLOCK_ACCESS_FS_MAKE_REG
    | LANDLOCK_ACCESS_FS_MAKE_SOCK
    | LANDLOCK_ACCESS_FS_MAKE_FIFO
    | LANDLOCK_ACCESS_FS_MAKE_BLOCK
    | LANDLOCK_ACCESS_FS_MAKE_SYM
)
# Rights that only make sense on a directory; `landlock_add_rule` returns
# -EINVAL when any of these is granted on a regular file, so they are masked
# out before adding a rule on a non-directory path.
_DIRECTORY_ONLY_ACCESS = (
    LANDLOCK_ACCESS_FS_READ_DIR
    | LANDLOCK_ACCESS_FS_REMOVE_DIR
    | LANDLOCK_ACCESS_FS_REMOVE_FILE
    | LANDLOCK_ACCESS_FS_MAKE_CHAR
    | LANDLOCK_ACCESS_FS_MAKE_DIR
    | LANDLOCK_ACCESS_FS_MAKE_REG
    | LANDLOCK_ACCESS_FS_MAKE_SOCK
    | LANDLOCK_ACCESS_FS_MAKE_FIFO
    | LANDLOCK_ACCESS_FS_MAKE_BLOCK
    | LANDLOCK_ACCESS_FS_MAKE_SYM
    | LANDLOCK_ACCESS_FS_REFER
)

# Syscall numbers. x86_64, aarch64 and riscv64 all use the same asm-generic
# numbers for the three Landlock syscalls.
_SYSCALL_NUMBERS = {
    "x86_64": {
        "landlock_create_ruleset": 444,
        "landlock_add_rule": 445,
        "landlock_restrict_self": 446,
    },
    "aarch64": {
        "landlock_create_ruleset": 444,
        "landlock_add_rule": 445,
        "landlock_restrict_self": 446,
    },
    "riscv64": {
        "landlock_create_ruleset": 444,
        "landlock_add_rule": 445,
        "landlock_restrict_self": 446,
    },
}


# --------------------------------------------------------------------------- #
# ctypes structs (safe to define on every platform)                           #
# --------------------------------------------------------------------------- #

class _LandlockRulesetAttr(ctypes.Structure):
    """ABI v1..v3: only `handled_access_fs`."""

    _fields_ = [("handled_access_fs", ctypes.c_uint64)]


class _LandlockRulesetAttrV4(ctypes.Structure):
    """ABI v4+: adds `handled_access_net`."""

    _fields_ = [("handled_access_fs", ctypes.c_uint64),
                ("handled_access_net", ctypes.c_uint64)]


class _LandlockPathBeneathAttr(ctypes.Structure):
    """`struct landlock_path_beneath_attr` -- packed, 12 bytes, no reserved
    field (the Linux UAPI packs it with `__attribute__((packed))`)."""

    _layout_ = "ms"
    _pack_ = 1
    _fields_ = [("allowed_access", ctypes.c_uint64),
                ("parent_fd", ctypes.c_int32)]


class _LandlockNetPortAttr(ctypes.Structure):
    """`struct landlock_net_port_attr` -- two `__u64` fields, standard
    alignment (NOT packed), matching `linux/landlock.h`. Landlock filters TCP
    rules by port only; it does not distinguish loopback vs non-loopback IP
    addresses at the Landlock layer."""

    _fields_ = [("allowed_access", ctypes.c_uint64),
                ("port", ctypes.c_uint64)]


_libc_handle = None
_libc_lock = threading.Lock()


def _libc():
    """The process's libc (global symbol table), loaded lazily and cached."""
    global _libc_handle
    if _libc_handle is None:
        with _libc_lock:
            if _libc_handle is None:
                libc = ctypes.CDLL(None, use_errno=True)
                libc.syscall.restype = ctypes.c_long
                _libc_handle = libc
    return _libc_handle


def _sc(name) -> int | None:
    """The syscall number for `name` on this machine, or None (unsupported)."""
    numbers = _SYSCALL_NUMBERS.get(platform.machine().lower())
    if numbers is None:
        return None
    return numbers[name]


def _syscall(number, *args) -> int:
    """`libc.syscall(number, *args)`; `args` must already be ctypes-typed
    (`c_void_p`, `c_size_t`, `c_uint32`, `c_int`, ...) so a 64-bit `size_t`
    marshals correctly on aarch64/riscv64 (raw Python ints default to c_int)."""
    return int(_libc().syscall(ctypes.c_long(number), *args))


def landlock_abi_version() -> int:
    """The kernel Landlock ABI version (>= 1), or 0 when unsupported.

    Queries `syscall(SYS_landlock_create_ruleset, NULL, 0,
    LANDLOCK_CREATE_RULESET_VERSION)`. Returns 0 on non-Linux, an unknown
    architecture, or a kernel that predates Landlock.
    """
    if not sys.platform.startswith("linux"):
        return 0
    number = _sc("landlock_create_ruleset")
    if number is None:
        return 0
    try:
        rc = _syscall(number, ctypes.c_void_p(None), ctypes.c_size_t(0),
                      ctypes.c_uint32(LANDLOCK_CREATE_RULESET_VERSION))
    except (AttributeError, OSError):
        return 0
    if rc < 1:
        return 0
    return rc


# --------------------------------------------------------------------------- #
# rule helpers (Linux only)                                                   #
# --------------------------------------------------------------------------- #

def _prctl() -> int:
    """`prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0)`; returns -1 off-Linux."""
    if not sys.platform.startswith("linux"):
        return -1
    libc = _libc()
    prctl = libc.prctl
    prctl.restype = ctypes.c_int
    prctl.argtypes = [ctypes.c_int, ctypes.c_ulong, ctypes.c_ulong,
                      ctypes.c_ulong, ctypes.c_ulong]
    return int(prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0))


def _create_ruleset(abi: int, handled_fs: int, handled_net: int) -> int:
    number = _sc("landlock_create_ruleset")
    if number is None:
        return -1
    if abi >= 4:
        attr = _LandlockRulesetAttrV4(handled_fs, handled_net)
        size = ctypes.sizeof(_LandlockRulesetAttrV4)
    else:
        attr = _LandlockRulesetAttr(handled_fs)
        size = ctypes.sizeof(_LandlockRulesetAttr)
    return _syscall(number, ctypes.c_void_p(ctypes.addressof(attr)),
                    ctypes.c_size_t(size), ctypes.c_uint32(0))


def _mask_directory_only(allowed_access: int, is_dir: bool) -> int:
    """Mask out directory-only access bits for a non-directory path: granting
    them there makes `landlock_add_rule` return -EINVAL."""
    if is_dir:
        return allowed_access
    return allowed_access & ~_DIRECTORY_ONLY_ACCESS


def _add_path_rule(ruleset_fd: int, path: str, allowed_access: int) -> int:
    """Add a `LANDLOCK_RULE_PATH_BENEATH` rule; returns -1 on any failure.

    Directory-only access bits are masked out when `path` is a regular file,
    since granting them there makes `landlock_add_rule` return -EINVAL.
    """
    if not sys.platform.startswith("linux"):
        return -1
    number = _sc("landlock_add_rule")
    if number is None:
        return -1
    try:
        is_dir = Path(path).is_dir()
    except OSError:
        is_dir = False
    allowed_access = _mask_directory_only(allowed_access, is_dir)
    flags = getattr(os, "O_PATH", 0) | getattr(os, "O_CLOEXEC", 0)
    if not flags:
        flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return -1
    try:
        attr = _LandlockPathBeneathAttr(allowed_access, fd)
        return _syscall(number, ctypes.c_int(ruleset_fd),
                        ctypes.c_uint32(LANDLOCK_RULE_PATH_BENEATH),
                        ctypes.c_void_p(ctypes.addressof(attr)),
                        ctypes.c_uint32(0))
    finally:
        os.close(fd)


def _add_net_port_rule(ruleset_fd: int, port: int, allowed_access: int) -> int:
    """Add a `LANDLOCK_RULE_NET_PORT` rule granting `allowed_access` on the
    exact TCP `port`; returns -1 on any failure (or off-Linux)."""
    if not sys.platform.startswith("linux"):
        return -1
    number = _sc("landlock_add_rule")
    if number is None:
        return -1
    attr = _LandlockNetPortAttr(allowed_access, port)
    return _syscall(number, ctypes.c_int(ruleset_fd),
                    ctypes.c_uint32(LANDLOCK_RULE_NET_PORT),
                    ctypes.c_void_p(ctypes.addressof(attr)),
                    ctypes.c_uint32(0))


def _restrict_self(ruleset_fd: int) -> int:
    number = _sc("landlock_restrict_self")
    if number is None:
        return -1
    return _syscall(number, ctypes.c_int(ruleset_fd), ctypes.c_uint32(0))


def _handled_access(abi: int, network: bool) -> tuple[int, int]:
    """`(handled_access_fs, handled_access_net)` for this ABI / network flag."""
    write = _ACCESS_FS_WRITE
    if abi >= 2:
        write |= LANDLOCK_ACCESS_FS_REFER
    if abi >= 3:
        write |= LANDLOCK_ACCESS_FS_TRUNCATE
    if abi >= 9:
        # Pathname Unix-domain socket connects/sendmsg recipients are gated by
        # their own filesystem right (ABI v9+). Handling it here denies
        # foreign sockets by default; the writable root rules below grant it
        # inside the allowed trees (the project/private temp).
        write |= LANDLOCK_ACCESS_FS_RESOLVE_UNIX
    handled_fs = _ACCESS_FS_READ | write | LANDLOCK_ACCESS_FS_EXECUTE
    handled_net = 0
    if abi >= 4 and not network:
        # An empty allowlist on a handled access DENIES it: with no TCP rules
        # added, every bind/connect is refused. On ABI < 4 there is no network
        # filter at all, which `probe()`/`sandbox.shadow_network_isolation()`
        # must report honestly rather than pretend.
        handled_net = LANDLOCK_ACCESS_NET_BIND_TCP | LANDLOCK_ACCESS_NET_CONNECT_TCP
    return handled_fs, handled_net


# --------------------------------------------------------------------------- #
# public API                                                                  #
# --------------------------------------------------------------------------- #

def build_wrapper_argv(
    argv: list[str],
    *,
    root: Path,
    mode: str,               # "read-only" | "workspace-write"
    extra_rw: list[Path],
    guarded: tuple[str, ...],
    network: bool = False,
    allowed_loopback_ports: tuple[int, ...] = (),
    net_only: bool = False,
    loopback_only: bool = False,
    userns_helper: str = "",
    private_tmp: str | Path | None = None,
    read_roots: list[Path] | tuple[Path, ...] | None = None,
    shared_tmp: bool = True,
) -> list[str]:
    """Return `[sys.executable, '-m', 'pedacito.sandbox_linux', ... , '--',
    *argv]` so Landlock restrictions apply inside the fresh child process
    before `os.execvp` without multithreaded `preexec_fn` hazards.

    `net_only=True` emits `--net-only` + `--allow-tcp-port` flags (no `--mode`/
    `--root`/`--rw`/`--guarded`), for chaining inside `bwrap` where the
    filesystem/secret/PID isolation is already bwrap's.

    `private_tmp` (read-only mode) names the isolated private temp dir the
    wrapper should grant write access to; when omitted the wrapper creates one
    itself and cleans it up on exit (the host `/tmp` is never granted)."""
    args = [sys.executable, "-m", "pedacito.sandbox_linux"]
    if net_only:
        args.append("--net-only")
        for port in allowed_loopback_ports:
            args += ["--allow-tcp-port", str(port)]
        return args + ["--", *argv]
    args += ["--mode", mode]
    args += ["--root", str(root)]
    for p in extra_rw:
        args += ["--rw", str(p)]
    for name in guarded:
        args += ["--guarded", str(name)]
    for path in read_roots or ():
        args += ["--read-root", str(path)]
    if not shared_tmp:
        args.append("--no-shared-tmp")
    if network:
        args.append("--network")
    if loopback_only and not network:
        args.append("--loopback-only")
    if userns_helper:
        args += ["--userns-helper", str(userns_helper)]
    for port in allowed_loopback_ports:
        args += ["--allow-tcp-port", str(port)]
    if private_tmp is not None:
        args += ["--private-tmp", str(private_tmp)]
    return args + ["--", *argv]


def strip_die_with_parent(argv: list[str]) -> list[str]:
    """Drop bwrap's ``--die-with-parent`` flag for intentionally detached servers.

    Background dev servers started by ``processes.start`` (GUI ``/api/procs``
    and CLI ``pdc serve --``) must outlive the launching HTTP request thread or
    short-lived CLI process. Bubblewrap's ``--die-with-parent`` installs
    ``PR_SET_PDEATHSIG`` against the spawning thread, so keeping the flag would
    SIGKILL the server as soon as that thread/process exits. Only the bwrap
    prefix is rewritten; every other argv is returned unchanged.
    """
    args = list(argv or [])
    if not args:
        return args
    if os.path.basename(str(args[0])).lower() != "bwrap":
        return args
    out: list[str] = []
    seen_separator = False
    for idx, token in enumerate(args):
        if not seen_separator and token == "--":
            seen_separator = True
            out.append(token)
            continue
        if not seen_separator and idx > 0 and token == "--die-with-parent":
            continue
        out.append(token)
    return out


def probe() -> tuple[bool, str]:
    """Run a no-op child through `python -m pedacito.sandbox_linux` to prove
    Landlock ruleset creation + `PR_SET_NO_NEW_PRIVS` + `landlock_restrict_self`
    work in this environment. Returns `(ok, detail_or_error)`."""
    if not sys.platform.startswith("linux"):
        return False, "not Linux"
    try:
        abi = landlock_abi_version()
        if abi < 1:
            return False, "Landlock unavailable (ABI 0)"
        root = Path(os.getcwd()).resolve()
        argv = build_wrapper_argv(
            [sys.executable, "-c", "pass"], root=root, mode="workspace-write",
            extra_rw=[], guarded=(), network=False)
        r = subprocess.run(argv, capture_output=True, timeout=10,
                           stdin=subprocess.DEVNULL)
        ok = r.returncode == 0
        why = "" if ok else (r.stderr.decode("utf-8", "replace").strip()
                             .splitlines() or ["failed to start"])[-1][:160]
    except (OSError, subprocess.SubprocessError) as exc:
        ok, why = False, str(exc)[:160]
    return ok, why


# --------------------------------------------------------------------------- #
# entrypoint                                                                  #
# --------------------------------------------------------------------------- #

def _fail(message: str) -> "None":
    print(f"[sandbox_linux] {message}", file=sys.stderr)
    sys.exit(1)


class _Parsed(NamedTuple):
    mode: str | None
    root: str | None
    extra_rw: list[str]
    guarded: list[str]
    network: bool
    target: list[str]
    allowed_ports: list[int]
    net_only: bool
    private_tmp: str | None
    read_roots: list[str] = []
    shared_tmp: bool = True
    loopback_only: bool = False
    userns_helper: str = ""


def _parse_argv(argv: list[str]) -> _Parsed:
    """Parse the wrapper argv, failing closed on any unknown flag, missing
    value, or an omitted `--mode`."""
    mode: str | None = None
    root: str | None = None
    extra_rw: list[str] = []
    guarded: list[str] = []
    allowed_ports: list[int] = []
    net_only = False
    loopback_only = False
    userns_helper = ""
    network = False
    private_tmp: str | None = None
    read_roots: list[str] = []
    shared_tmp = True
    target: list[str] = []
    i = 0
    n = len(argv)

    def _value(flag: str) -> str:
        nonlocal i
        if i + 1 >= n:
            _fail(f"{flag} requires a value")
        v = argv[i + 1]
        if v == "--":
            _fail(f"{flag} requires a value")
        i += 2
        return v

    while i < n:
        a = argv[i]
        if a == "--":
            target = argv[i + 1:]
            break
        if a == "--mode":
            mode = _value("--mode")
            continue
        if a == "--root":
            root = _value("--root")
            continue
        if a == "--rw":
            extra_rw.append(_value("--rw"))
            continue
        if a == "--guarded":
            guarded.append(_value("--guarded"))
            continue
        if a == "--network":
            network = True
            i += 1
            continue
        if a == "--net-only":
            net_only = True
            i += 1
            continue
        if a == "--loopback-only":
            loopback_only = True
            i += 1
            continue
        if a == "--userns-helper":
            userns_helper = _value("--userns-helper")
            continue
        if a == "--private-tmp":
            private_tmp = _value("--private-tmp")
            continue
        if a == "--read-root":
            read_roots.append(_value("--read-root"))
            continue
        if a == "--no-shared-tmp":
            shared_tmp = False
            i += 1
            continue
        if a == "--allow-tcp-port":
            raw = _value("--allow-tcp-port")
            try:
                port = int(raw)
            except (TypeError, ValueError):
                _fail(f"invalid --allow-tcp-port value {raw!r}")
            if not (1 <= port <= 65535):
                _fail(f"invalid --allow-tcp-port value {raw!r}")
            allowed_ports.append(port)
            continue
        if a.startswith("-"):
            _fail(f"unknown flag {a!r}")
        _fail(f"unexpected argument {a!r}")
    return _Parsed(mode, root, extra_rw, guarded, network, target,
                   allowed_ports, net_only, private_tmp, read_roots, shared_tmp,
                   loopback_only, userns_helper)


def _private_tmp_path(private_tmp: str | Path | None) -> Path:
    """The private temp dir a read-only Landlock run may write: the caller's
    explicit `private_tmp`, else a freshly created isolated directory (never
    the shared host `/tmp`)."""
    if private_tmp:
        return Path(str(private_tmp)).resolve()
    try:
        return Path(tempfile.mkdtemp(prefix="pedacito-landlock-tmp-")).resolve()
    except OSError as exc:
        _fail(f"cannot create a private temp dir: {exc}")
        return Path("/")  # pragma: no cover - _fail exits


def _enter_loopback_netns(userns_helper: str = "") -> bool:
    """Enter a private user+net namespace with only loopback up, or False.

    Landlock ABI v4+ can allow/deny TCP only by PORT, so it cannot safely
    grant localhost while denying arbitrary remote hosts. A fresh network
    namespace gives exactly the desired loopback-only boundary: the process
    keeps its host uid/gid through a 1:1 uid/gid map, loopback is brought up,
    and no external route exists. When the parent process is already
    Landlock-confined (--protect-config), /proc/self/uid_map writes are denied
    by design; a pre-Landlock helper (userns_helper name) writes the 1:1 map
    on our behalf after we connect over an abstract Unix socket. Returns
    False when unprivileged namespaces are unavailable; callers then keep
    Landlock's full TCP denial (fail-closed, never widening to the host
    network).
    """
    if not sys.platform.startswith("linux"):
        return False
    helper_conn = None
    try:
        uid = os.getuid()
        gid = os.getgid()
        libc = _libc()
        libc.unshare.restype = ctypes.c_int
        libc.unshare.argtypes = [ctypes.c_int]
        if userns_helper:
            import socket
            helper_conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            helper_conn.settimeout(5.0)
            # Abstract Unix sockets are network-namespace scoped, so connect
            # BEFORE unsharing the new network namespace; the established
            # connection remains usable afterwards.
            helper_conn.connect("\0" + str(userns_helper))
        if int(libc.unshare(_CLONE_NEWUSER | _CLONE_NEWNET)) != 0:
            if helper_conn is not None:
                helper_conn.close()
            return False
        if helper_conn is not None:
            helper_conn.sendall(str(os.getpid()).encode("ascii"))
            reply = helper_conn.recv(64)
            helper_conn.close()
            helper_conn = None
            if reply != b"OK":
                return False
        else:
            try:
                with open("/proc/self/setgroups", "w", encoding="utf-8") as fh:
                    fh.write("deny\n")
            except OSError:
                pass
            try:
                with open("/proc/self/uid_map", "w", encoding="utf-8") as fh:
                    fh.write(f"0 {uid} 1\n")
                with open("/proc/self/gid_map", "w", encoding="utf-8") as fh:
                    fh.write(f"0 {gid} 1\n")
            except OSError:
                return False
        for fn, names in (
            ("setresgid", (ctypes.c_uint, ctypes.c_uint, ctypes.c_uint)),
            ("setresuid", (ctypes.c_uint, ctypes.c_uint, ctypes.c_uint)),
        ):
            call = getattr(libc, fn, None)
            if call is not None:
                call.argtypes = list(names)
                call.restype = ctypes.c_int
                call(0, 0, 0)
        # Bring `lo` up via a datagram socket ioctl (no external `ip` tool).
        import fcntl
        import socket
        import struct
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            req = struct.pack("16sh", b"lo\0", 0)
            res = fcntl.ioctl(sock.fileno(), _SIOCGIFFLAGS, req)
            flags = struct.unpack("16sh", res)[1]
            fcntl.ioctl(
                sock.fileno(), _SIOCSIFFLAGS,
                struct.pack("16sh", b"lo\0", int(flags) | _IFF_UP))
        finally:
            sock.close()
        return True
    except Exception:
        if helper_conn is not None:
            try:
                helper_conn.close()
            except Exception:
                pass
        return False


def apply_landlock(
    root: Path,
    mode: str,
    extra_rw: list[str],
    network: bool,
    allowed_loopback_ports: tuple[int, ...] = (),
    *,
    net_only: bool = False,
    loopback_only: bool = False,
    userns_helper: str = "",
    private_tmp: str | Path | None = None,
    read_roots: list[str | Path] | tuple[str | Path, ...] | None = None,
    shared_tmp: bool = True,
) -> None:
    """Apply Landlock restrictions in-process: `PR_SET_NO_NEW_PRIVS`, a
    ruleset, the filesystem rules (unless `net_only`), the loopback TCP port
    rules, and `landlock_restrict_self`.

    `net_only=True` applies ONLY the TCP network ruleset (no filesystem rules),
    for chaining inside `bwrap`, which already provides filesystem/secret/PID
    isolation.

    In `read-only` mode the ONLY writable tree is a dedicated private temp
    directory (`private_tmp`, or one created here) -- never the shared host
    `/tmp`, so a `/tmp`-hosted workspace (or another user's temp files) can
    never be written. `TMPDIR`/`TMP`/`TEMP` are repointed at that directory."""
    abi = landlock_abi_version()
    if abi < 1:
        _fail("Landlock is unavailable on this kernel (ABI 0)")

    loopback_netns = False
    if loopback_only and not network and not net_only:
        loopback_netns = _enter_loopback_netns(userns_helper)
    effective_network = bool(network or loopback_netns)

    if _prctl() != 0:
        _fail(f"prctl(PR_SET_NO_NEW_PRIVS) failed (errno {ctypes.get_errno()})")

    if net_only:
        if abi < 4:
            _fail("Landlock ABI < 4 cannot filter TCP ports")
        handled_fs, handled_net = 0, (
            LANDLOCK_ACCESS_NET_BIND_TCP | LANDLOCK_ACCESS_NET_CONNECT_TCP)
    else:
        handled_fs, handled_net = _handled_access(abi, effective_network)

    ruleset = _create_ruleset(abi, handled_fs, handled_net)
    if ruleset < 0:
        _fail(f"landlock_create_ruleset failed (errno {ctypes.get_errno()})")

    try:
        if not net_only:
            read_exec = _ACCESS_FS_READ | LANDLOCK_ACCESS_FS_EXECUTE
            if read_roots is None:
                if _add_path_rule(ruleset, "/", read_exec) < 0:
                    _fail("landlock_add_rule(/) failed")
            else:
                seen_read: set[str] = set()
                for raw in read_roots:
                    rpath = Path(str(raw))
                    key = str(rpath)
                    if key in seen_read:
                        continue
                    seen_read.add(key)
                    if not rpath.exists():
                        continue
                    if _add_path_rule(ruleset, key, read_exec) < 0:
                        _fail(f"landlock_add_rule({key}) failed")
                if not seen_read:
                    _fail("--read-root requires at least one path")
            writable = [] if mode == "read-only" \
                else [root, *[Path(p) for p in extra_rw]]
            for path in writable:
                if _add_path_rule(ruleset, str(path), handled_fs) < 0:
                    _fail(f"landlock_add_rule({path}) failed")
            # `guarded` cannot be enforced (Landlock rules are additive-only),
            # so it is intentionally not applied -- `sandbox.status()` discloses
            # this.
            if mode == "read-only":
                # Read-only may write ONLY its own private temp dir, never the
                # shared host /tmp.
                tmp = _private_tmp_path(private_tmp)
                if _add_path_rule(ruleset, str(tmp), handled_fs) < 0:
                    _fail(f"landlock_add_rule({tmp}) failed")
                os.environ["TMPDIR"] = str(tmp)
                os.environ["TMP"] = str(tmp)
                os.environ["TEMP"] = str(tmp)
            elif private_tmp is not None:
                tmp = Path(str(private_tmp)).resolve()
                if not any(Path(p).resolve() == tmp for p in writable):
                    if _add_path_rule(ruleset, str(tmp), handled_fs) < 0:
                        _fail(f"landlock_add_rule({tmp}) failed")
                os.environ["TMPDIR"] = str(tmp)
                os.environ["TMP"] = str(tmp)
                os.environ["TEMP"] = str(tmp)
            elif shared_tmp:
                tmp = Path(tempfile.gettempdir()).resolve()
                if tmp == Path("/"):
                    _fail("private temp directory resolves to '/', refusing")
                if _add_path_rule(ruleset, str(tmp), handled_fs) < 0:
                    _fail(f"landlock_add_rule({tmp}) failed")
            # Allow writing to standard null/tty device nodes (needed by pytest
            # capture, subprocess DEVNULL, and POSIX CLI tools).
            dev_rw = LANDLOCK_ACCESS_FS_READ_FILE | LANDLOCK_ACCESS_FS_WRITE_FILE
            if abi >= 3:
                dev_rw |= LANDLOCK_ACCESS_FS_TRUNCATE
            for dev in ("/dev/null", "/dev/tty"):
                if Path(dev).exists():
                    _add_path_rule(ruleset, dev, dev_rw)

        # Loopback TCP port scoping: an empty allowlist on a handled access
        # DENIES it; each approved port adds a CONNECT rule for that exact
        # port. (Landlock TCP rules filter by port, not loopback vs non-
        # loopback IP.)
        if abi >= 4 and not effective_network:
            for port in allowed_loopback_ports:
                if _add_net_port_rule(ruleset, port,
                                      LANDLOCK_ACCESS_NET_CONNECT_TCP) < 0:
                    _fail(f"landlock_add_rule(net port {port}) failed")

        if _restrict_self(ruleset) != 0:
            _fail(f"landlock_restrict_self failed (errno {ctypes.get_errno()})")
    finally:
        os.close(ruleset)


def main(argv: list[str] | None = None) -> None:
    if argv is None:
        argv = sys.argv[1:]
    # Landlock's read set can hide ~/.gitconfig from the confined target
    # (git then exits 128 with "Permission denied").  Default git to ignore
    # system/global config unless the caller explicitly supplied an override.
    os.environ.setdefault("GIT_CONFIG_NOSYSTEM", "1")
    os.environ.setdefault("GIT_CONFIG_GLOBAL", "/dev/null")
    parsed = _parse_argv(argv)
    mode = parsed.mode
    root = parsed.root
    extra_rw = parsed.extra_rw
    network = parsed.network
    target = parsed.target
    allowed_ports = tuple(sorted(set(parsed.allowed_ports)))
    net_only = parsed.net_only

    if net_only:
        if not target:
            _fail("missing target argv after '--'")
        apply_landlock(Path(os.getcwd()), "workspace-write", [], False,
                       allowed_ports, net_only=True)
        os.execvp(target[0], target)

    if mode is None:
        _fail("--mode is required (read-only | workspace-write)")
    if mode not in ("read-only", "workspace-write"):
        _fail(f"unsupported --mode {mode!r}")
    if not target:
        _fail("missing target argv after '--'")
    if root is None:
        root = os.getcwd()
    root_path = Path(root)

    # A read-only run needs its own private temp dir (never the shared host
    # /tmp). When the caller did not pass `--private-tmp`, create it here in the
    # still-unrestricted parent, then fork so the CHILD applies Landlock and
    # execs the target while the PARENT (which must stay unrestricted to write
    # /tmp) reaps it and removes the private temp dir on exit.
    private_tmp = parsed.private_tmp
    own_tmp = mode == "read-only" and not private_tmp
    if own_tmp:
        try:
            private_tmp = tempfile.mkdtemp(prefix="pedacito-landlock-tmp-")
        except OSError as exc:
            _fail(f"cannot create a private temp dir: {exc}")

    if own_tmp:
        pid = os.fork()
        if pid == 0:
            # Child: apply Landlock (which repoints TMPDIR/TMP/TEMP at the
            # private dir) and exec the target. Never fall through to the
            # parent's cleanup path.
            try:
                apply_landlock(root_path, mode, extra_rw, network, allowed_ports,
                               loopback_only=parsed.loopback_only,
                               userns_helper=parsed.userns_helper,
                               private_tmp=private_tmp,
                               read_roots=(parsed.read_roots or None),
                               shared_tmp=parsed.shared_tmp)
                os.execvp(target[0], target)
            except OSError:
                os._exit(126)
            os._exit(127)  # pragma: no cover - execvp never returns
        # Parent: wait for the child, then remove the private temp dir (still
        # writable here) and exit with the child's status, translating a
        # signal-killed child (`-sig`) to the POSIX `128 + sig` convention.
        _, status = os.waitpid(pid, 0)
        try:
            shutil.rmtree(private_tmp, ignore_errors=True)
        finally:
            code = os.waitstatus_to_exitcode(status)
            sys.exit(code if code >= 0 else 128 - code)

    apply_landlock(root_path, mode, extra_rw, network, allowed_ports,
                   loopback_only=parsed.loopback_only,
                   userns_helper=parsed.userns_helper,
                   private_tmp=parsed.private_tmp,
                   read_roots=(parsed.read_roots or None),
                   shared_tmp=parsed.shared_tmp)
    os.execvp(target[0], target)


if __name__ == "__main__":
    main()
