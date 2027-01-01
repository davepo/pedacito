"""OS-enforced temporary isolation and protected configuration (WP-9508 08c).

Two explicit runtime modes are provided on top of the frozen instance
identity in :mod:`pedacito.instances`:

``--isolated``
    Runs a disposable instance from a fresh owner-only private home/settings
    directory with a sanitized environment, an explicit resource allowlist and
    an OS boundary (Landlock, bubblewrap or Seatbelt) established before
    configuration, tools or model calls run.  Personal settings are never
    copied.  The boundary is inherited by every child process.

``--protect-config``
    Protects the active instance's configuration path from agent tools,
    helpers, path aliases (symlinks/hardlinks) and child processes.  Intentional
    owner writes go through an in-process authenticated context (and, when the
    OS boundary is active, an out-of-sandbox owner broker).  The existing
    self-hosting install guard and rollback paths are untouched.

This module is stdlib-only and must stay safe to import before
``pedacito.config`` or logging is initialised.
"""

from __future__ import annotations

import atexit
import base64
import glob
import hmac
import json
import os
import secrets
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from . import instances

ENV_ISOLATED = "PEDACITO_ISOLATED"
ENV_PROTECT_CONFIG = "PEDACITO_PROTECT_CONFIG"
ENV_GUI_BACKEND = "PEDACITO_GUI_BACKEND"
ENV_PROTECT_CONFIG_WRAPPED = "PEDACITO_PROTECT_CONFIG_WRAPPED"
ENV_ISOLATION_BACKEND = "PEDACITO_ISOLATION_BACKEND"
ENV_ISOLATION_ROOT = "PEDACITO_ISOLATION_ROOT"
ENV_ISOLATION_CHILD = "PEDACITO_ISOLATION_CHILD"
ENV_ISOLATE_ALLOW_PATHS = "PEDACITO_ISOLATED_ALLOW_PATHS"
ENV_ISOLATE_ALLOW_PORTS = "PEDACITO_ISOLATED_ALLOW_PORTS"
ENV_ISOLATE_KEEP = "PEDACITO_ISOLATED_KEEP"

MODE_ISOLATED = "isolated"
MODE_PROTECT_CONFIG = "protect-config"
_MODES = (MODE_ISOLATED, MODE_PROTECT_CONFIG)

_MARKER_NAME = ".pedacito-isolated.json"

#: The only inherited environment variables an isolated run may keep.
ISOLATED_ENV_ALLOWLIST = frozenset({
    "PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC",
    "LANG", "LANGUAGE", "LC_ALL", "LC_CTYPE", "LC_MESSAGES", "TZ",
    "TERM", "COLORTERM", "NO_COLOR", "FORCE_COLOR",
    "PYTHONPATH", "PYTHONHOME", "PYTHONIOENCODING", "PYTHONUTF8",
    "VIRTUAL_ENV", "CONDA_PREFIX", "LD_LIBRARY_PATH",
    "CI", "NO_PROXY", "no_proxy",
})

# Never keep a variable that even looks like a credential.
_SECRET_ENV_MARKERS = (
    "KEY", "TOKEN", "SECRET", "PASSWORD", "PASSWD", "CREDENTIAL",
    "AUTH", "COOKIE", "PROXY",
)

_SAFE_CONFIG = (
    "# Disposable isolated configuration (synthetic; never copied from the"
    " user).\n"
    "check_for_updates = false\n"
    "auto_refresh_model_catalog = false\n"
    "auto_route_allow_hosted = false\n"
    "sandbox = true\n"
    "sandbox_network = false\n"
)


class IsolationError(RuntimeError):
    """Base error for isolation preparation, verification and enforcement."""


class IsolationUnsupportedError(IsolationError):
    """The requested mode cannot be enforced by a supported native backend."""


class IsolationBackendError(IsolationError):
    """A selected OS backend failed to establish the requested boundary."""


class BootstrapGuardError(IsolationError):
    """The running package is an editable/in-place self-target."""


class ProtectedConfigError(IsolationError, PermissionError):
    """A write touched protected configuration outside the owner path."""


@dataclass(frozen=True)
class BackendCapabilities:
    """Verified capabilities of one native OS isolation backend."""

    backend: str
    platform: str
    native: bool
    supported_modes: frozenset[str]
    filesystem_allowlist: bool
    deny_paths: bool
    symlink_denied: bool
    hardlink_guard: bool
    child_process_enforced: bool
    network_denied: bool
    owner_only_paths: bool
    detail: str = ""
    unsupported_reason: str = ""

    def supports(self, mode: str) -> bool:
        return _normalize_mode(mode) in self.supported_modes

    def to_dict(self) -> dict:
        return {
            "backend": self.backend,
            "platform": self.platform,
            "native": self.native,
            "supported_modes": sorted(self.supported_modes),
            "filesystem_allowlist": self.filesystem_allowlist,
            "deny_paths": self.deny_paths,
            "symlink_denied": self.symlink_denied,
            "hardlink_guard": self.hardlink_guard,
            "child_process_enforced": self.child_process_enforced,
            "network_denied": self.network_denied,
            "owner_only_paths": self.owner_only_paths,
            "detail": self.detail,
            "unsupported_reason": self.unsupported_reason,
        }


@dataclass
class IsolatedEnvironment:
    """Owner-only disposable environment and its resource allowlist."""

    root: Path
    home: Path
    config_dir: Path
    state_dir: Path
    cache_dir: Path
    data_dir: Path
    tmp_dir: Path
    logs_dir: Path
    instance_name: str
    instances_dir: Path
    identity: instances.InstanceIdentity
    backend: str
    project_roots: tuple[Path, ...] = ()
    allowed_paths: tuple[Path, ...] = ()
    allowed_ports: tuple[int, ...] = ()
    denied_paths: tuple[Path, ...] = ()
    environment: dict[str, str] = field(default_factory=dict)
    marker: Path | None = None
    keep: bool = False
    created_at: float = 0.0

    def to_dict(self) -> dict:
        return {
            "root": str(self.root),
            "home": str(self.home),
            "config_dir": str(self.config_dir),
            "state_dir": str(self.state_dir),
            "cache_dir": str(self.cache_dir),
            "data_dir": str(self.data_dir),
            "tmp_dir": str(self.tmp_dir),
            "logs_dir": str(self.logs_dir),
            "instance_name": self.instance_name,
            "instances_dir": str(self.instances_dir),
            "identity": self.identity.to_dict(),
            "backend": self.backend,
            "project_roots": [str(p) for p in self.project_roots],
            "allowed_paths": [str(p) for p in self.allowed_paths],
            "allowed_ports": list(self.allowed_ports),
            "denied_paths": [str(p) for p in self.denied_paths],
            "keep": self.keep,
            "created_at": self.created_at,
        }


# ---------------------------------------------------------------------------
# small path / platform helpers
# ---------------------------------------------------------------------------

def _is_windows() -> bool:
    return os.name == "nt" or sys.platform == "win32"


def _is_darwin() -> bool:
    return sys.platform == "darwin" or sys.platform.startswith("darwin")


def _is_linux() -> bool:
    return sys.platform.startswith("linux")


def _platform_name() -> str:
    if _is_windows():
        return "windows"
    if _is_darwin():
        return "darwin"
    if _is_linux():
        return "linux"
    return sys.platform or "unknown"


def _env_flag(name: str, env=None) -> bool:
    env_map = os.environ if env is None else env
    return str(env_map.get(name, "")).strip().lower() in (
        "1", "true", "yes", "on")


def is_gui_backend_process(env=None) -> bool:
    """True when this process is the spawned confined GUI backend child."""
    return _env_flag(ENV_GUI_BACKEND, env)


def is_protect_config_wrapped(env=None) -> bool:
    """True when an external OS wrapper already confines this process."""
    return _env_flag(ENV_PROTECT_CONFIG_WRAPPED, env)


def split_gui_protect_config_supported(platform: str | None = None) -> bool:
    """Linux and macOS support an unconfined desktop shell + confined backend."""
    plat = (platform if platform is not None else _platform_name())
    text = str(plat or "").strip().lower()
    return text.startswith("linux") or text.startswith("darwin")


def defer_protect_config_for_split_gui(args, *, protect_config: bool = False,
                                       env=None, platform: str | None = None,
                                       isolated: bool = False) -> bool:
    """True when the CLI parent GUI shell must defer protect-config to a child.

    The parent QtWebEngine shell stays unconfined; the spawned backend child
    enforces Landlock/Seatbelt and inherits the boundary for all agent work.
    Isolated runs keep their existing single-process boundary.
    """
    if str(getattr(args, "cmd", "") or "") != "gui":
        return False
    env_map = os.environ if env is None else env
    requested = bool(protect_config) or _env_flag(ENV_PROTECT_CONFIG, env_map)
    if not requested:
        return False
    if is_gui_backend_process(env_map):
        return False
    if isolated:
        return False
    return split_gui_protect_config_supported(platform)


def split_gui_protect_config_plan(project=None, *, env=None
                                  ) -> tuple[tuple[Path, ...], tuple[Path, ...]]:
    """Protected paths and writable roots for a split GUI backend child.

    Mirrors the CLI protect-config plan without mutating process state, for
    spawn-time Seatbelt/bubblewrap wrappers.  Runtime directories are created
    before the wrapper/Landlock boundary so the backend can write state,
    cache, logs, locks, sockets, workers and temp files.
    """
    ident = instances.frozen_identity()
    if ident is None:
        if env is not None:
            ident = instances.resolve_instance(env=env)
        else:
            ident = instances.get_instance_identity()
    protected = _dedupe_paths(
        [ident.config_dir, ident.user_config, ident.themes_file])
    project_roots: list[Path] = []
    if project:
        try:
            candidate = _real(Path(str(project)).expanduser())
        except Exception:
            candidate = None
        if candidate is not None and candidate.exists():
            project_roots.append(
                candidate if candidate.is_dir() else candidate.parent)
    cwd = _real(os.getcwd())
    if not project_roots and not _looks_like_pedacito_source(cwd):
        project_roots.append(cwd)
    runtime_dirs = [
        ident.state_dir, ident.cache_dir, ident.logs_dir,
        ident.locks_dir, ident.sockets_dir, ident.workers_dir, ident.tmp_dir,
    ]
    for rt_dir in runtime_dirs:
        rp = _real(rt_dir)
        if any(_within(prot, rp) or _within(rp, prot)
               for prot in protected):
            continue
        if not rp.exists():
            try:
                rp.mkdir(parents=True, exist_ok=True, mode=0o700)
            except OSError:
                pass
    roots = _filter_write_roots([*project_roots, *runtime_dirs], protected)
    if not roots:
        roots = _filter_write_roots((cwd,), protected)
    return tuple(protected), tuple(roots)


def process_group_spawn_kwargs() -> dict:
    """Popen kwargs placing a child in its own process group/session."""
    kwargs: dict = {}
    if os.name == "posix":
        kwargs["start_new_session"] = True
    elif os.name == "nt":
        flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        if flags:
            kwargs["creationflags"] = flags
    return kwargs


def terminate_process_group(proc, *, timeout: float = 5.0):
    """Terminate a child process and its process group; never raises."""
    if proc is None:
        return None
    try:
        rc = proc.poll()
    except Exception:
        rc = None
    if rc is not None:
        return rc
    pid = getattr(proc, "pid", None)
    if os.name == "posix" and hasattr(os, "killpg"):
        import signal as _signal
        pgid = pid
        try:
            if pid:
                pgid = os.getpgid(pid)
        except OSError:
            pgid = pid
        try:
            if pgid:
                os.killpg(pgid, _signal.SIGTERM)
            else:
                proc.terminate()
        except (OSError, ProcessLookupError):
            try:
                proc.terminate()
            except Exception:
                pass
        try:
            return proc.wait(timeout=timeout)
        except Exception:
            pass
        try:
            if pgid:
                os.killpg(pgid, _signal.SIGKILL)
        except (OSError, ProcessLookupError):
            pass
        try:
            return proc.wait(timeout=timeout)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
            try:
                return proc.wait(timeout=2.0)
            except Exception:
                return proc.poll()
    try:
        proc.terminate()
    except Exception:
        pass
    try:
        return proc.wait(timeout=timeout)
    except Exception:
        pass
    try:
        proc.kill()
    except Exception:
        pass
    try:
        return proc.wait(timeout=timeout)
    except Exception:
        return proc.poll()


def arm_parent_death_signal(*, env=None) -> bool:
    """Linux: SIGTERM a split GUI backend child if its parent process dies.

    Only acts in the spawned confined GUI backend (``PEDACITO_GUI_BACKEND=1``)
    on Linux; a portable no-op elsewhere.  Also exits immediately if the parent
    already disappeared during cold start (reparented / ppid changed).
    """
    if not _is_linux():
        return False
    env_map = os.environ if env is None else env
    if not is_gui_backend_process(env_map):
        return False
    try:
        import ctypes
        import signal as _signal
    except Exception:
        return False
    try:
        parent_pid = int(os.getppid())
        if parent_pid <= 1:
            os._exit(128 + int(_signal.SIGTERM))
            return True
        try:
            libc = ctypes.CDLL(None, use_errno=True)
        except TypeError:
            libc = ctypes.CDLL(None)
        prctl = getattr(libc, "prctl", None)
        if prctl is None:
            return False
        prctl.restype = ctypes.c_int
        prctl.argtypes = [
            ctypes.c_int, ctypes.c_ulong, ctypes.c_ulong,
            ctypes.c_ulong, ctypes.c_ulong,
        ]
        # PR_SET_PDEATHSIG = 1
        rc = int(prctl(1, int(_signal.SIGTERM), 0, 0, 0))
        if rc != 0:
            return False
        if int(os.getppid()) != parent_pid or int(os.getppid()) == 1:
            try:
                sys.stderr.flush()
            except Exception:
                pass
            os._exit(128 + int(_signal.SIGTERM))
        return True
    except Exception:
        return False


def _real(path: Path | str) -> Path:
    try:
        return Path(path).expanduser().resolve()
    except (OSError, RuntimeError, ValueError):
        return Path(os.path.abspath(os.path.expanduser(str(path))))


def _within(child: Path | str, parent: Path | str) -> bool:
    try:
        Path(child).relative_to(Path(parent))
        return True
    except ValueError:
        return False


def _normalize_mode(mode: str) -> str:
    value = str(mode or "").strip().lower().replace("_", "-")
    if value in ("isolated", "isolation"):
        return MODE_ISOLATED
    if value in ("protect-config", "protected", "protect"):
        return MODE_PROTECT_CONFIG
    raise IsolationError(f"unknown isolation mode {mode!r}")


def _dedupe_paths(paths) -> tuple[Path, ...]:
    out: list[Path] = []
    seen: set[str] = set()
    for raw in paths or ():
        if raw is None:
            continue
        try:
            p = _real(raw)
        except (TypeError, ValueError):
            continue
        key = os.path.normcase(str(p))
        if key in seen:
            continue
        seen.add(key)
        out.append(p)
    return tuple(out)


# ---------------------------------------------------------------------------
# native backend detection and capabilities
# ---------------------------------------------------------------------------

_PROBE_CACHE: dict[tuple[str, str], bool] = {}
_PROBE_LOCK = threading.Lock()


def reset_backend_cache() -> None:
    """Forget cached native backend probe results (tests/reload helper)."""
    with _PROBE_LOCK:
        _PROBE_CACHE.clear()


def _probe_bwrap() -> bool:
    bwrap = shutil.which("bwrap")
    if not bwrap:
        return False
    key = ("bwrap", bwrap)
    with _PROBE_LOCK:
        if key in _PROBE_CACHE:
            return _PROBE_CACHE[key]
    true = shutil.which("true") or "/usr/bin/true"
    try:
        done = subprocess.run(
            [bwrap, "--die-with-parent", "--new-session", "--ro-bind", "/", "/",
             "--", true],
            capture_output=True, timeout=5, stdin=subprocess.DEVNULL)
        ok = done.returncode == 0
    except (OSError, subprocess.SubprocessError):
        ok = False
    with _PROBE_LOCK:
        _PROBE_CACHE[key] = ok
    return ok


def _landlock_abi() -> int:
    try:
        from . import sandbox_linux
        return int(sandbox_linux.landlock_abi_version())
    except Exception:
        return 0


def _bwrap_capabilities() -> BackendCapabilities:
    """bubblewrap: native mount/network/PID namespace boundary.

    It fully supports ``--isolated``; protected configuration is also
    supported by hiding/read-only-binding the protected paths for child
    commands and through the owner-side in-process guards (parent process
    write denial requires Landlock on Linux or Seatbelt on macOS).  We only
    advertise protect-config when we can also enforce the parent boundary.
    """
    if not _probe_bwrap():
        return BackendCapabilities(
            backend="bwrap", platform="linux", native=False,
            supported_modes=frozenset(), filesystem_allowlist=True,
            deny_paths=True, symlink_denied=True, hardlink_guard=True,
            child_process_enforced=True, network_denied=True,
            owner_only_paths=True,
            unsupported_reason="bubblewrap (bwrap) is not installed or cannot start here")
    return BackendCapabilities(
        backend="bwrap", platform="linux", native=True,
        supported_modes=frozenset({MODE_ISOLATED}),
        filesystem_allowlist=True, deny_paths=True, symlink_denied=True,
        hardlink_guard=True, child_process_enforced=True,
        network_denied=True, owner_only_paths=True,
        detail=("bubblewrap mount/PID/network namespaces support "
                "--isolated; child command hiding of protected config is used "
                "when Landlock provides the parent boundary"),
        unsupported_reason=(
            "bubblewrap alone cannot restrict the already-running parent "
            "process; --protect-config requires Landlock on Linux"))


def _landlock_capabilities() -> BackendCapabilities:
    abi = _landlock_abi()
    if abi < 1:
        return BackendCapabilities(
            backend="landlock", platform="linux", native=False,
            supported_modes=frozenset(), filesystem_allowlist=True,
            deny_paths=True, symlink_denied=True, hardlink_guard=True,
            child_process_enforced=True, network_denied=False,
            owner_only_paths=True,
            unsupported_reason="Landlock is unavailable on this kernel (ABI 0)")
    modes = {MODE_PROTECT_CONFIG}
    if abi >= 4:
        modes.add(MODE_ISOLATED)
    detail = (
        f"Landlock ABI v{abi}: additive filesystem allowlist and inherited "
        "child restrictions"
        + ("; TCP egress deny/scoped ports (ABI v4+)" if abi >= 4 else
           "; Landlock ABI < 4 cannot deny outbound TCP"))
    return BackendCapabilities(
        backend="landlock", platform="linux", native=True,
        supported_modes=frozenset(modes), filesystem_allowlist=True,
        deny_paths=True, symlink_denied=True, hardlink_guard=True,
        child_process_enforced=True, network_denied=abi >= 4,
        owner_only_paths=True, detail=detail,
        unsupported_reason=(
            "" if MODE_ISOLATED in modes else
            "Landlock ABI < 4 cannot enforce default-denied outbound network "
            "for --isolated"))


def _seatbelt_capabilities() -> BackendCapabilities:
    exe = shutil.which("sandbox-exec")
    if not exe:
        return BackendCapabilities(
            backend="seatbelt", platform="darwin", native=False,
            supported_modes=frozenset(), filesystem_allowlist=True,
            deny_paths=True, symlink_denied=True, hardlink_guard=True,
            child_process_enforced=True, network_denied=True,
            owner_only_paths=True,
            unsupported_reason="macOS sandbox-exec is not available")
    return BackendCapabilities(
        backend="seatbelt", platform="darwin", native=True,
        supported_modes=frozenset({MODE_ISOLATED, MODE_PROTECT_CONFIG}),
        filesystem_allowlist=True, deny_paths=True, symlink_denied=True,
        hardlink_guard=True, child_process_enforced=True,
        network_denied=True, owner_only_paths=True,
        detail="macOS Seatbelt (sandbox-exec) profile with file deny/allow rules")


def _win_capabilities() -> BackendCapabilities:
    return BackendCapabilities(
        backend="win_restricted", platform="windows", native=False,
        supported_modes=frozenset(), filesystem_allowlist=False,
        deny_paths=False, symlink_denied=False, hardlink_guard=False,
        child_process_enforced=False, network_denied=False,
        owner_only_paths=True,
        unsupported_reason=(
            "win_restricted (Job Object + Low Integrity token) cannot deny "
            "reads of user profile files or outbound network without an "
            "AppContainer; --isolated and --protect-config are refused"))


def available_backends(*, platform: str | None = None,
                       env=None) -> dict[str, BackendCapabilities]:
    """Native backend capabilities for this (or a simulated) platform.

    A backend is included only when it is present on this host.  Unsupported
    platforms/backends return an empty map so callers fail closed.
    """
    plat = platform or _platform_name()
    out: dict[str, BackendCapabilities] = {}
    if plat == "linux":
        bwrap = _bwrap_capabilities()
        if bwrap.native:
            out["bwrap"] = bwrap
        landlock = _landlock_capabilities()
        if landlock.native:
            out["landlock"] = landlock
    elif plat == "darwin":
        seatbelt = _seatbelt_capabilities()
        if seatbelt.native:
            out["seatbelt"] = seatbelt
    elif plat == "windows":
        # Kept in the table as an explicit refusal explanation when asked for.
        win = _win_capabilities()
        out[win.backend] = win
    return out


def backend_capabilities(backend: str | None = None, *,
                         platform: str | None = None,
                         env=None) -> BackendCapabilities | None:
    backends = available_backends(platform=platform, env=env)
    if backend is None:
        return None
    return backends.get(str(backend))


def supported_modes(backend: str | None = None, *, platform: str | None = None,
                    env=None) -> frozenset[str]:
    caps = backend_capabilities(backend, platform=platform, env=env)
    if caps is None:
        return frozenset()
    return caps.supported_modes


def select_backend(mode: str = MODE_ISOLATED, *, requested: str | None = None,
                   platform: str | None = None, env=None
                   ) -> BackendCapabilities:
    """Select a native backend that actually supports ``mode`` or refuse."""
    normalized = _normalize_mode(mode)
    env_map = os.environ if env is None else env
    req = requested
    if req is None:
        req = str(env_map.get(ENV_ISOLATION_BACKEND, "") or "").strip() or None
    backends = available_backends(platform=platform, env=env_map)
    if req:
        requested_name = str(req).strip().lower()
        caps = backends.get(requested_name)
        if caps is None:
            raise IsolationUnsupportedError(
                f"requested isolation backend {requested_name!r} is not "
                f"available or is not a supported native backend on "
                f"{platform or _platform_name()} "
                f"(available: {', '.join(sorted(backends)) or 'none'})")
        if not caps.native:
            raise IsolationUnsupportedError(
                f"isolation backend {requested_name!r} is unsupported: "
                f"{caps.unsupported_reason or 'not native'}")
        if normalized not in caps.supported_modes:
            raise IsolationUnsupportedError(
                f"isolation backend {requested_name!r} does not support "
                f"--{normalized}: "
                f"{caps.unsupported_reason or 'unsupported mode'}")
        return caps

    # Preference order: full mount namespace first, otherwise pure kernel
    # Landlock (Linux), Seatbelt (macOS).
    order = {
        MODE_ISOLATED: ("bwrap", "landlock", "seatbelt"),
        MODE_PROTECT_CONFIG: ("landlock", "bwrap", "seatbelt"),
    }[normalized]
    reasons: list[str] = []
    # On Linux prefer Landlock for --isolated when ABI v4+ is available: its
    # read allowlist is strictly additive and denies arbitrary sibling paths,
    # not only a fixed deny list.
    if _is_linux() and platform is None and normalized == MODE_ISOLATED:
        ll = backends.get("landlock")
        if ll is not None and ll.supports(normalized):
            return ll
    for name in order:
        caps = backends.get(name)
        if caps is None:
            continue
        if caps.supports(normalized):
            return caps
        reasons.append(f"{name}: {caps.unsupported_reason or 'mode unsupported'}")
    if not backends:
        raise IsolationUnsupportedError(
            f"no supported native OS isolation backend is available on "
            f"{platform or _platform_name()}; refusing --{normalized}")
    detail = "; ".join(reasons)
    raise IsolationUnsupportedError(
        f"no native OS backend supports --{normalized} on "
        f"{platform or _platform_name()}: {detail}")


def isolation_status(*, runtime_only: bool = False) -> dict:
    """Return active flags only for UI refreshes, otherwise include diagnostics."""
    iso = _ACTIVE_ISO
    active_protected = bool(_PROTECT_STATE.active)
    flags = {"isolated": iso is not None, "protect_config": active_protected}
    if runtime_only:
        return flags
    caps = None
    try:
        mode = MODE_ISOLATED if iso is not None else MODE_PROTECT_CONFIG
        caps = select_backend(mode) if (iso is not None or active_protected) else None
    except IsolationError as exc:
        caps = None
        detail = str(exc)
    else:
        detail = caps.detail if caps is not None else ""
    backends = {name: cap.to_dict()
                for name, cap in available_backends().items()}
    return {
        "mode": (MODE_ISOLATED if iso is not None else
                 MODE_PROTECT_CONFIG if active_protected else ""),
        **flags,
        "backend": (iso.backend if iso is not None else
                    (caps.backend if caps is not None and active_protected else "")),
        "native": bool(caps.native) if caps is not None else False,
        "supported_modes": sorted(caps.supported_modes) if caps is not None else [],
        "available_backends": backends,
        "settings_path": str(iso.config_dir) if iso is not None else
        (str(_PROTECT_STATE.dirs[0]) if _PROTECT_STATE.dirs else ""),
        "owner_only": bool(iso is not None),
        "protected_paths": [str(p) for p in _PROTECT_STATE.paths],
        "detail": detail,
    }


# ---------------------------------------------------------------------------
# owner-only settings path and environment sanitization
# ---------------------------------------------------------------------------

def _owner_uid() -> int:
    getter = getattr(os, "geteuid", None)
    return int(getter()) if callable(getter) else -1


def _check_owner_only(path: Path, *, want_file: bool = False) -> None:
    try:
        st = path.lstat()
    except OSError as exc:
        raise IsolationError(f"isolation path {path} is missing: {exc}") from exc
    if stat.S_ISLNK(st.st_mode):
        raise IsolationError(f"isolation path {path} is a symlink; refusing")
    if want_file and not stat.S_ISREG(st.st_mode):
        raise IsolationError(f"isolation setting {path} is not a regular file")
    if not want_file and not stat.S_ISDIR(st.st_mode):
        raise IsolationError(f"isolation path {path} is not a directory")
    uid = _owner_uid()
    if uid >= 0 and getattr(st, "st_uid", uid) != uid:
        raise IsolationError(
            f"isolation path {path} is owned by uid {st.st_uid}, not {uid}")
    if os.name != "nt" and (stat.S_IMODE(st.st_mode) & 0o077):
        raise IsolationError(
            f"isolation path {path} is not owner-only "
            f"(mode {oct(stat.S_IMODE(st.st_mode))})")


def verify_owner_only_paths(env: IsolatedEnvironment) -> None:
    """Verify every isolated settings/runtime path is owner-only, not linked."""
    dirs = (env.root, env.home, env.config_dir, env.state_dir,
            env.cache_dir, env.data_dir, env.tmp_dir, env.logs_dir,
            env.instances_dir)
    for path in dirs:
        _check_owner_only(Path(path), want_file=False)
    for path in (Path(env.config_dir) / "config.toml",
                 Path(env.home) / ".config" / "pedacito" / "config.toml"):
        if path.exists() or path.is_symlink():
            _check_owner_only(path, want_file=True)


def _mkdir_owner_only(path: Path) -> Path:
    p = Path(path)
    if p.is_symlink():
        raise IsolationError(f"refusing symlinked isolated directory {p}")
    if p.exists() and not p.is_dir():
        raise IsolationError(f"isolated path {p} exists and is not a directory")
    p.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name != "nt":
        os.chmod(p, 0o700)
    return p


def _write_owner_only_file(path: Path, text: str) -> None:
    p = Path(path)
    if p.is_symlink():
        raise IsolationError(f"refusing symlinked isolated setting {p}")
    p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name != "nt":
        os.chmod(p.parent, 0o700)
    fd = os.open(str(p), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
    finally:
        if os.name != "nt":
            try:
                os.chmod(p, 0o600)
            except OSError:
                pass


def _looks_secret_env(name: str) -> bool:
    upper = name.upper()
    return any(marker in upper for marker in _SECRET_ENV_MARKERS)


def _safe_inherited_env(env_map: dict) -> dict[str, str]:
    out: dict[str, str] = {}
    for key in sorted(ISOLATED_ENV_ALLOWLIST):
        if key not in env_map:
            continue
        if _looks_secret_env(key):
            continue
        val = env_map.get(key)
        if isinstance(val, str):
            out[key] = val
    return out


def sanitized_environment(env_map: dict, iso: IsolatedEnvironment, *,
                          instance_name: str | None = None) -> dict[str, str]:
    """Allowlisted environment for isolated execution (no secrets/proxies)."""
    out = _safe_inherited_env(env_map)
    name = instance_name or iso.instance_name
    home = str(iso.home)
    out.update({
        "HOME": home,
        "USERPROFILE": home,
        "APPDATA": str(iso.home / ".config"),
        "LOCALAPPDATA": str(iso.home / ".local" / "share"),
        "XDG_CONFIG_HOME": str(iso.home / ".config"),
        "XDG_STATE_HOME": str(iso.home / ".local" / "state"),
        "XDG_CACHE_HOME": str(iso.home / ".cache"),
        "XDG_DATA_HOME": str(iso.home / ".local" / "share"),
        "TMPDIR": str(iso.tmp_dir),
        "TMP": str(iso.tmp_dir),
        "TEMP": str(iso.tmp_dir),
        instances.ENV_INSTANCE: name,
        instances.ENV_INSTANCES_DIR: str(iso.instances_dir),
        ENV_ISOLATED: "1",
        ENV_PROTECT_CONFIG: "0",
        ENV_ISOLATION_BACKEND: iso.backend,
        ENV_ISOLATION_ROOT: str(iso.root),
        "PEDACITO_CHECK_FOR_UPDATES": "0",
        "PEDACITO_AUTO_REFRESH_MODEL_CATALOG": "0",
        "PEDACITO_OFFLINE": "1",
    })
    return out


def _parse_allow_paths(raw, base: Path | None = None) -> list[Path]:
    items: list[Path] = []
    if raw is None:
        return items
    if isinstance(raw, (str, os.PathLike)):
        raw_items = [raw]
    else:
        raw_items = list(raw)
    for entry in raw_items:
        for piece in str(entry or "").split(os.pathsep):
            text = piece.strip()
            if not text:
                continue
            p = Path(text).expanduser()
            if not p.is_absolute() and base is not None:
                p = base / p
            items.append(_real(p))
    return items


def _parse_allow_ports(raw) -> tuple[int, ...]:
    if raw is None:
        return ()
    if isinstance(raw, int):
        raw_items = [raw]
    elif isinstance(raw, str):
        raw_items = [x for x in raw.replace(";", ",").replace(" ", ",").split(",") if x.strip()]
    else:
        raw_items = list(raw)
    ports: set[int] = set()
    for item in raw_items:
        if isinstance(item, str):
            value = item.strip()
            if not value:
                continue
            try:
                port = int(value)
            except ValueError as exc:
                raise IsolationError(f"invalid isolated allow port {item!r}") from exc
        else:
            port = item
        if isinstance(port, bool) or not isinstance(port, int) \
                or not (1 <= port <= 65535):
            raise IsolationError(f"invalid isolated allow port {port!r}")
        ports.add(port)
    return tuple(sorted(ports))


def _validate_allowed_paths(paths, denied: tuple[Path, ...], root: Path
                            ) -> tuple[Path, ...]:
    out: list[Path] = []
    home = _real(Path.home()) if os.environ.get("HOME") else None
    for raw in paths:
        p = _real(raw)
        if p == Path(p.anchor) or p == home:
            raise IsolationError(
                f"refusing overly broad isolated resource allowlist path {p}")
        if _within(p, root) or _within(root, p):
            # Private root is always allowed; other overlapping broad paths
            # are rejected rather than silently widening the boundary.
            if _within(p, root):
                continue
            raise IsolationError(
                f"refusing isolated resource allowlist path {p} that contains "
                "the private isolation root")
        for blocked in denied:
            if _within(p, blocked) or _within(blocked, p):
                raise IsolationError(
                    f"refusing isolated resource allowlist path {p}: overlaps "
                    f"denied path {blocked}")
        if p not in out:
            out.append(p)
    return tuple(out)


def _collect_denied_paths(env_map: dict, iso_root: Path) -> tuple[Path, ...]:
    """Real personal/builder, credential and agent paths to deny."""
    ident = instances.personal_identity(env=env_map)
    raw: list[Path] = [
        ident.config_dir, ident.state_dir, ident.cache_dir, ident.instances_dir,
        ident.user_config, ident.themes_file,
    ]
    home = Path(env_map.get("USERPROFILE") or env_map.get("HOME")
                or str(Path.home()))
    bases: set[Path] = {
        home / ".config", home / ".local" / "state", home / ".local" / "share",
        home / ".cache",
    }
    for key in ("XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_DATA_HOME",
                "XDG_CACHE_HOME", "APPDATA", "LOCALAPPDATA"):
        val = env_map.get(key)
        if val:
            bases.add(Path(str(val)))
    for base in bases:
        for pattern in ("pedacito", "pedacito-*"):
            try:
                for match in glob.glob(str(base / pattern)):
                    raw.append(Path(match))
            except OSError:
                continue
    # Credentials, keyrings, agent/harness sockets and configs.
    for rel in (
            ".ssh", ".gnupg", ".aws", ".azure", ".kube", ".docker",
            ".config/gcloud", ".config/gh", ".config/opencode",
            ".local/share/opencode", ".config/openchamber",
            ".local/state/opencode", ".local/state/openchamber",
            ".local/share/keyrings", ".gnome2/keyrings",
            ".var/app/ai.opencode.opencode/config/pedacito",
            ".config/pedacito-builder", ".local/state/pedacito-builder",
            ".local/share/pedacito-builder", "Library/Keychains"):
        raw.append(home / rel)
    for rel in (".netrc", ".git-credentials", ".npmrc", ".pypirc",
                ".pgpass", ".my.cnf", ".boto", ".bash_history",
                ".zsh_history"):
        raw.append(home / rel)
    if env_map.get(instances.ENV_INSTANCE):
        try:
            selected = instances.resolve_instance(env=env_map)
            raw.extend([selected.config_dir, selected.state_dir,
                        selected.cache_dir, selected.user_config])
        except Exception:
            pass
    denied: list[Path] = []
    for p in raw:
        try:
            rp = _real(p)
        except Exception:
            continue
        if rp == Path(rp.anchor) or _within(rp, iso_root) \
                or _within(iso_root, rp):
            continue
        if rp not in denied:
            denied.append(rp)
    return tuple(denied)


def _denied_files(denied: tuple[Path, ...]) -> list[Path]:
    files: list[Path] = []
    seen: set[str] = set()
    for entry in denied:
        try:
            if entry.is_file() and not entry.is_symlink():
                key = str(entry)
                if key not in seen:
                    seen.add(key)
                    files.append(entry)
                continue
            if not entry.is_dir():
                continue
            count = 0
            for base, dirs, names in os.walk(entry, followlinks=False):
                if count >= 5000:
                    break
                for name in names:
                    p = Path(base) / name
                    count += 1
                    if count >= 5000:
                        break
                    try:
                        st = p.lstat()
                    except OSError:
                        continue
                    if stat.S_ISREG(st.st_mode):
                        key = str(p)
                        if key not in seen:
                            seen.add(key)
                            files.append(p)
        except OSError:
            continue
    return files


def _find_hardlink_aliases(denied: tuple[Path, ...],
                           search_roots: tuple[Path, ...]
                           ) -> list[tuple[Path, Path]]:
    """Hardlink aliases inside allowed roots to denied/foreign files."""
    protected: dict[tuple[int, int], Path] = {}
    for p in _denied_files(denied):
        try:
            st = p.stat()
        except OSError:
            continue
        if st.st_nlink > 1:
            protected[(st.st_dev, st.st_ino)] = p
    aliases: list[tuple[Path, Path]] = []
    links: dict[tuple[int, int], int] = {}
    first: dict[tuple[int, int], tuple[Path, int]] = {}
    for root in search_roots:
        if not root.exists():
            continue
        try:
            if root.is_file():
                candidates = [root]
            else:
                candidates = []
                count = 0
                for base, dirs, names in os.walk(root, followlinks=False):
                    dirs[:] = [d for d in dirs
                               if d not in (".git", "node_modules", ".venv",
                                            "__pycache__")]
                    for name in names:
                        count += 1
                        if count > 20000:
                            break
                        candidates.append(Path(base) / name)
                    if count > 20000:
                        break
        except OSError:
            continue
        for p in candidates:
            try:
                st = p.lstat()
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode) and st.st_nlink > 1:
                key = (st.st_dev, st.st_ino)
                original = protected.get(key)
                if original is not None:
                    aliases.append((p, original))
                    if len(aliases) >= 20:
                        return aliases
                links[key] = links.get(key, 0) + 1
                first.setdefault(key, (p, st.st_nlink))
    # Any hardlink whose other link(s) live outside the allowed roots points
    # at an unapproved/foreign inode; fail closed rather than leak it.
    for key, (p, nlink) in first.items():
        if nlink > links.get(key, 0):
            aliases.append((p, p))
            if len(aliases) >= 20:
                break
    return aliases


# ---------------------------------------------------------------------------
# external bootstrap / self-hosting guard
# ---------------------------------------------------------------------------

def _active_package_dir() -> Path | None:
    try:
        import pedacito
        file = getattr(pedacito, "__file__", None)
        if not file:
            return None
        return Path(file).resolve().parent
    except Exception:
        return None


def _looks_like_pedacito_source(root: Path) -> bool:
    init = root / "pedacito" / "__init__.py"
    pyproject = root / "pyproject.toml"
    if not (init.is_file() and pyproject.is_file()):
        return False
    try:
        text = pyproject.read_text(encoding="utf-8")
    except OSError:
        return False
    return ('name = "pedacito"' in text or "name = 'pedacito'" in text)


def enforce_external_bootstrap(target_root: Path | str | None = None, *,
                               package_dir: Path | str | None = None,
                               mode: str = MODE_ISOLATED) -> dict:
    """Refuse an editable-in-place self-target; return the verified paths.

    The running package/interpreter must be external to a Pedacito source tree
    being targeted.  This preserves the self-hosting install guard without
    importing the heavier campaign modules.
    """
    if target_root is None:
        return {"safe": True, "self_target": False, "mode": mode}
    root = _real(target_root)
    pkg = _real(package_dir) if package_dir is not None else _active_package_dir()
    inside = bool(pkg is not None and _within(pkg, root))
    self_target = _looks_like_pedacito_source(root)
    if inside and (self_target or mode in _MODES):
        raise BootstrapGuardError(
            "refusing to run against an editable in-place install: the "
            f"running pedacito package ({pkg}) is inside target_root "
            f"({root}). Use an isolated builder venv or a separate git "
            "worktree outside the target; the bootstrap must be external.")
    return {
        "safe": True,
        "self_target": self_target,
        "editable_in_place": inside,
        "package_path": str(pkg) if pkg is not None else "",
        "target_root": str(root),
        "mode": mode,
    }


# ---------------------------------------------------------------------------
# public flags and isolated environment lifecycle
# ---------------------------------------------------------------------------

def extract_isolation_flags(argv) -> tuple[list[str], bool, bool]:
    """Strip ``--isolated`` / ``--protect-config`` before ``--``."""
    args = [str(a) for a in (argv or [])]
    out: list[str] = []
    isolated = False
    protect_config = False
    i = 0
    while i < len(args):
        token = args[i]
        if token == "--":
            out.extend(args[i:])
            break
        if token == "--isolated":
            isolated = True
            i += 1
            continue
        if token == "--protect-config":
            protect_config = True
            i += 1
            continue
        out.append(token)
        i += 1
    return out, isolated, protect_config


def _guess_project_roots(argv, *, cwd: Path | None = None,
                         env=None) -> tuple[Path, ...]:
    """Extract explicit project/root paths from raw argv (stdlib-only)."""
    env_map = os.environ if env is None else env
    base = _real(cwd or env_map.get("PWD") or os.getcwd())
    candidates: list[Path] = []
    args = [str(a) for a in (argv or [])]
    i = 0
    while i < len(args):
        tok = args[i]
        if tok == "--":
            break
        if tok in ("--root", "--project") and i + 1 < len(args):
            candidates.append(Path(args[i + 1]).expanduser())
            i += 2
            continue
        if tok.startswith("--root=") or tok.startswith("--project="):
            candidates.append(Path(tok.split("=", 1)[1]).expanduser())
            i += 1
            continue
        i += 1
    out: list[Path] = []
    for p in candidates:
        if not p.is_absolute():
            p = base / p
        rp = _real(p)
        if rp not in out:
            out.append(rp)
    return tuple(out)


def _project_roots_from_args(args, *, cwd: Path | None = None) -> tuple[Path, ...]:
    base = _real(cwd or os.getcwd())
    roots: list[Path] = []
    if getattr(args, "root", None):
        p = Path(args.root).expanduser()
        roots.append(_real(p if p.is_absolute() else base / p))
    for attr in ("paths", "project"):
        raw = getattr(args, attr, None)
        if isinstance(raw, (str, os.PathLike)):
            raw = [raw]
        for item in raw or ():
            text = str(item or "").strip()
            if not text:
                continue
            p = Path(text).expanduser()
            if not p.is_absolute():
                p = base / p
            if p.exists():
                roots.append(_real(p if p.is_dir() else p.parent))
    deduped: list[Path] = []
    for p in roots:
        if p not in deduped:
            deduped.append(p)
    return tuple(deduped)


def _explicit_project_roots(args, raw_argv=(), *,
                            cwd: Path | None = None) -> tuple[Path, ...]:
    """Only explicitly supplied targets (not the parser's implicit '.')."""
    base = _real(cwd or os.getcwd())
    roots: list[Path] = []
    if getattr(args, "root", None):
        p = Path(args.root).expanduser()
        roots.append(_real(p if p.is_absolute() else base / p))
    for attr in ("paths", "project"):
        raw = getattr(args, attr, None)
        if isinstance(raw, (str, os.PathLike)):
            raw = [raw]
        for item in raw or ():
            text = str(item or "").strip()
            if not text or text == ".":
                continue
            p = Path(text).expanduser()
            if not p.is_absolute():
                p = base / p
            if p.exists():
                roots.append(_real(p if p.is_dir() else p.parent))
    for p in _guess_project_roots(raw_argv, cwd=base):
        if p not in roots:
            roots.append(p)
    deduped: list[Path] = []
    for p in roots:
        if p not in deduped:
            deduped.append(p)
    return tuple(deduped)


def _default_write_roots(iso: IsolatedEnvironment) -> tuple[Path, ...]:
    roots: list[Path] = [iso.root, *iso.project_roots, *iso.allowed_paths]
    return _dedupe_paths(roots)


def _runtime_read_roots() -> list[Path]:
    """System/runtime/package roots needed to execute Python and Pedacito."""
    roots: list[Path] = []
    seen: set[str] = set()

    def add(raw) -> None:
        if not raw:
            return
        try:
            p = _real(raw)
        except Exception:
            return
        key = os.path.normcase(str(p))
        if key in seen:
            return
        if not p.exists():
            return
        try:
            if p == p.parent or p in (Path("/tmp"), Path("/var/tmp"),
                                      Path("/home"), Path("/mnt")):
                return
            if p == Path(os.path.expanduser("~")).resolve():
                return
        except (OSError, ValueError, RuntimeError):
            return
        seen.add(key)
        roots.append(p)

    for p in ("/usr", "/bin", "/sbin", "/lib", "/lib64", "/etc", "/dev",
              "/proc", "/sys"):
        add(p)
    for p in (sys.prefix, sys.base_prefix, Path(sys.executable).parent):
        add(p)
    for entry in list(sys.path):
        if entry:
            add(entry)
    pkg = _active_package_dir()
    if pkg is not None:
        add(pkg)
        add(pkg.parent)
    for entry in str(os.environ.get("PATH", "") or "").split(os.pathsep):
        if entry:
            add(entry)
    return roots


def _isolation_read_roots(iso: IsolatedEnvironment) -> list[Path]:
    roots = _runtime_read_roots()
    seen = {os.path.normcase(str(p)) for p in roots}
    for p in [iso.root, *iso.project_roots, *iso.allowed_paths]:
        if p is None:
            continue
        rp = _real(p)
        key = os.path.normcase(str(rp))
        if key not in seen and rp.exists():
            seen.add(key)
            roots.append(rp)
    return roots


def _check_denied_overlap(denied: tuple[Path, ...], roots, *,
                          what: str = "allowed read path") -> None:
    for blocked in denied:
        if not (blocked.exists() or blocked.is_symlink()):
            continue
        for root in roots:
            r = _real(root)
            if _within(blocked, r):
                raise IsolationUnsupportedError(
                    f"protected/denied path {blocked} lies inside {what} {r}; "
                    "the Landlock backend cannot deny a subpath of an allowed "
                    "root (use bubblewrap or a separate checkout)")
            if _within(r, blocked):
                raise IsolationUnsupportedError(
                    f"{what} {r} lies inside protected/denied path {blocked}")


def load_isolated_from_env(env=None) -> IsolatedEnvironment | None:
    """Reconstruct an already-created isolated environment inside a re-exec."""
    env_map = dict(os.environ if env is None else env)
    if str(env_map.get(ENV_ISOLATED, "")) not in ("1", "true", "yes", "on"):
        return None
    root_raw = str(env_map.get(ENV_ISOLATION_ROOT, "") or "")
    if not root_raw:
        return None
    root = _real(root_raw)
    marker = root / _MARKER_NAME
    if marker.is_symlink() or not marker.is_file():
        raise IsolationError(
            f"isolated child environment is missing its owner marker {marker}")
    _check_owner_only(marker, want_file=True)
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise IsolationError(f"cannot read isolated marker {marker}: {exc}") from exc
    if not isinstance(data, dict) or data.get("root") != str(root):
        raise IsolationError("isolated marker does not match the environment root")
    name = str(env_map.get(instances.ENV_INSTANCE) or data.get("instance_name") or "")
    if not name:
        raise IsolationError("isolated child has no instance name")
    manifest = instances.load_instance_manifest(
        name, instances_dir=root / "instances")
    if str(env_map.get(ENV_ISOLATION_CHILD, "")) in ("1", "true", "yes", "on"):
        # A namespace/PID wrapper re-execs this process with a new PID; adopt
        # the temporary private instance for the new live owner before the
        # normal fail-closed resolver runs.
        if not instances._owner_is_current(manifest):
            owner = instances._current_owner()
            manifest = dict(manifest)
            manifest.update(owner)
            instances._atomic_write_json(
                root / "instances" / name / instances.MANIFEST_NAME, manifest)
            manifest = instances.load_instance_manifest(
                name, instances_dir=root / "instances")
    identity = instances._identity_from_manifest(
        name, manifest, root / "instances")
    iso = IsolatedEnvironment(
        root=root,
        home=root / "home",
        config_dir=identity.config_dir,
        state_dir=identity.state_dir,
        cache_dir=identity.cache_dir,
        data_dir=root / "data",
        tmp_dir=root / "tmp",
        logs_dir=root / "logs",
        instance_name=name,
        instances_dir=root / "instances",
        identity=identity,
        backend=str(data.get("backend") or env_map.get(ENV_ISOLATION_BACKEND) or ""),
        project_roots=_dedupe_paths(data.get("project_roots") or ()),
        allowed_paths=_dedupe_paths(data.get("allowed_paths") or ()),
        allowed_ports=tuple(int(x) for x in (data.get("allowed_ports") or ())),
        denied_paths=_dedupe_paths(data.get("denied_paths") or ()),
        environment=dict(env_map),
        marker=marker,
        keep=bool(data.get("keep") or str(env_map.get(ENV_ISOLATE_KEEP, ""))
                  in ("1", "true", "yes", "on")),
        created_at=float(data.get("created_at") or time.time()),
    )
    verify_owner_only_paths(iso)
    return iso


def _write_marker(iso: IsolatedEnvironment) -> None:
    data = {
        "schema_version": 1,
        "root": str(iso.root),
        "instance_name": iso.instance_name,
        "backend": iso.backend,
        "project_roots": [str(p) for p in iso.project_roots],
        "allowed_paths": [str(p) for p in iso.allowed_paths],
        "allowed_ports": list(iso.allowed_ports),
        "denied_paths": [str(p) for p in iso.denied_paths],
        "keep": bool(iso.keep),
        "created_at": iso.created_at,
    }
    marker = iso.root / _MARKER_NAME
    _write_owner_only_file(marker, json.dumps(data, indent=2, sort_keys=True) + "\n")
    iso.marker = marker


def create_isolated_environment(
    *, project_roots=(),
    allow_paths=(),
    allow_ports=None,
    env=None,
    backend: str | None = None,
    base_dir: Path | str | None = None,
    keep: bool | None = None,
    instance_name: str | None = None,
) -> IsolatedEnvironment:
    """Create a fresh owner-only isolated home/instance, without copying data."""
    env_map = dict(os.environ if env is None else env)
    caps = select_backend(MODE_ISOLATED, requested=backend, env=env_map)
    env_ports = _parse_allow_ports(env_map.get(ENV_ISOLATE_ALLOW_PORTS))
    ports = _parse_allow_ports(allow_ports) if allow_ports is not None else env_ports
    if allow_ports is not None and env_ports:
        ports = tuple(sorted(set(ports) | set(env_ports)))
    env_paths = _parse_allow_paths(env_map.get(ENV_ISOLATE_ALLOW_PATHS))
    cwd = _real(env_map.get("PWD") or Path.cwd())
    roots = _dedupe_paths([*_dedupe_paths(project_roots)])
    requested_paths = [*_parse_allow_paths(allow_paths, base=cwd), *env_paths]

    parent_dir = None
    if base_dir is not None:
        parent_dir = _mkdir_owner_only(_real(base_dir))
    root = Path(tempfile.mkdtemp(prefix="pedacito-isolated-", dir=str(parent_dir) if parent_dir else None))
    try:
        if os.name != "nt":
            os.chmod(root, 0o700)
        for name in ("home", "config", "state", "cache", "data", "tmp",
                     "logs", "instances"):
            _mkdir_owner_only(root / name)
        instances_dir = root / "instances"
        if instance_name:
            instances.validate_instance_name(instance_name)
        info = instances.create_instance(instance_name, temporary=True,
                                         instances_dir=instances_dir)
        identity = info.identity
        # Owner-only synthetic settings files (never copied from personal).
        _write_owner_only_file(identity.user_config, _SAFE_CONFIG)
        home_cfg_dir = _mkdir_owner_only(root / "home" / ".config" / "pedacito")
        _write_owner_only_file(home_cfg_dir / "config.toml", _SAFE_CONFIG)
        denied = _collect_denied_paths(env_map, root)
        allowed = _validate_allowed_paths(requested_paths, denied, root)
        keep_flag = bool(keep) if keep is not None else (
            str(env_map.get(ENV_ISOLATE_KEEP, "")) in ("1", "true", "yes", "on"))
        iso = IsolatedEnvironment(
            root=root,
            home=root / "home",
            config_dir=identity.config_dir,
            state_dir=identity.state_dir,
            cache_dir=identity.cache_dir,
            data_dir=root / "data",
            tmp_dir=root / "tmp",
            logs_dir=root / "logs",
            instance_name=info.name,
            instances_dir=instances_dir,
            identity=identity,
            backend=caps.backend,
            project_roots=roots,
            allowed_paths=allowed,
            allowed_ports=ports,
            denied_paths=denied,
            marker=root / _MARKER_NAME,
            keep=keep_flag,
            created_at=time.time(),
        )
        verify_owner_only_paths(iso)
        iso.environment = sanitized_environment(env_map, iso)
        _write_marker(iso)
        verify_owner_only_paths(iso)
        return iso
    except Exception:
        if str(env_map.get(ENV_ISOLATE_KEEP, "")) not in ("1", "true", "yes", "on"):
            shutil.rmtree(root, ignore_errors=True)
        raise


def apply_isolated_environment(iso: IsolatedEnvironment, *,
                               env=None) -> dict[str, str]:
    """Install the sanitized isolated environment into ``os.environ``."""
    if not iso.environment:
        iso.environment = sanitized_environment(
            dict(os.environ if env is None else env), iso)
    os.environ.clear()
    os.environ.update(iso.environment)
    return dict(iso.environment)


def _cleanup_marker_ok(iso: IsolatedEnvironment) -> bool:
    if not iso.marker or iso.marker.is_symlink() or not iso.marker.is_file():
        return False
    try:
        _check_owner_only(iso.marker, want_file=True)
        data = json.loads(iso.marker.read_text(encoding="utf-8"))
    except (OSError, ValueError, IsolationError):
        return False
    return isinstance(data, dict) and data.get("root") == str(iso.root)


class _CleanupGuardian:
    """Out-of-sandbox reaper for the private tree.

    Landlock (and a mount namespace) cannot remove the private root's parent
    directory once the boundary is active, so a tiny helper forked before the
    boundary waits for the parent to signal/exit and removes only the marked
    owner-only tree.
    """

    def __init__(self, iso: IsolatedEnvironment):
        if not hasattr(os, "fork"):
            raise IsolationUnsupportedError(
                "isolated cleanup guardian requires POSIX fork")
        read_fd, write_fd = os.pipe()
        self.root = iso.root
        self.marker = iso.marker or (iso.root / _MARKER_NAME)
        self._write_fd: int | None = write_fd
        pid = os.fork()
        if pid == 0:
            try:
                os.close(write_fd)
                try:
                    os.read(read_fd, 1)
                except OSError:
                    pass
                try:
                    os.close(read_fd)
                except OSError:
                    pass
                _guardian_cleanup(self.root, self.marker)
            finally:
                os._exit(0)
        os.close(read_fd)
        self.pid = pid
        self._closed = False

    def trigger(self) -> None:
        if self._closed:
            return
        self._closed = True
        fd, self._write_fd = self._write_fd, None
        if fd is not None:
            try:
                os.write(fd, b"x")
            except OSError:
                pass
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.waitpid(self.pid, 0)
        except (OSError, ChildProcessError):
            # Not our child (e.g. across a namespace re-exec): wait briefly
            # for the out-of-sandbox helper to finish removing the tree.
            deadline = time.time() + 2.0
            while self.root.exists() and time.time() < deadline:
                time.sleep(0.02)

    def detach(self) -> None:
        """Let the helper run when this process exits (used across re-exec)."""
        if self._write_fd is not None:
            try:
                os.set_inheritable(self._write_fd, True)
            except OSError:
                pass
            self._write_fd = None


_CLEANUP_GUARDIANS: dict[str, _CleanupGuardian] = {}


def _guardian_cleanup(root: Path, marker: Path) -> None:
    try:
        if root.is_symlink() or not root.is_dir():
            return
        if not marker or marker.is_symlink() or not marker.is_file():
            return
        st_root = root.lstat()
        if stat.S_ISLNK(st_root.st_mode):
            return
        uid = _owner_uid()
        if uid >= 0 and getattr(st_root, "st_uid", uid) != uid:
            return
        try:
            data = json.loads(marker.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(data, dict) or data.get("root") != str(root):
            return
        shutil.rmtree(root)
    except Exception:
        pass


def _start_cleanup_guardian(iso: IsolatedEnvironment) -> _CleanupGuardian | None:
    if os.name == "nt":
        return None
    key = str(iso.root)
    existing = _CLEANUP_GUARDIANS.get(key)
    if existing is not None and not existing._closed:
        return existing
    guardian = _CleanupGuardian(iso)
    _CLEANUP_GUARDIANS[key] = guardian
    return guardian


def cleanup_isolated_environment(iso: IsolatedEnvironment, *,
                                 force: bool = False) -> dict:
    """Remove only the private isolated tree created by this module."""
    if iso.keep and not force:
        return {"removed": False, "skipped": "keep requested", "root": str(iso.root)}
    if not _cleanup_marker_ok(iso):
        return {"removed": False, "skipped": "missing/foreign marker",
                "root": str(iso.root)}
    if iso.root.is_symlink() or not iso.root.is_dir():
        return {"removed": False, "skipped": "not a real directory",
                "root": str(iso.root)}
    uid = _owner_uid()
    try:
        st = iso.root.lstat()
    except OSError as exc:
        return {"removed": False, "skipped": str(exc), "root": str(iso.root)}
    if uid >= 0 and getattr(st, "st_uid", uid) != uid:
        return {"removed": False, "skipped": "owner mismatch",
                "root": str(iso.root)}
    skipped = ""
    try:
        instances.cleanup_instance(iso.instance_name,
                                   instances_dir=iso.instances_dir)
    except instances.InstanceLiveError as exc:
        skipped = str(exc)
    except instances.InstanceError:
        # Already removed, stale or cleaned by cleanup_stale; remove own tree
        # below only when it still has our marker.
        pass
    if skipped:
        return {"removed": False, "skipped": skipped, "root": str(iso.root)}
    guardian = _CLEANUP_GUARDIANS.get(str(iso.root))
    if guardian is not None and not guardian._closed:
        guardian.trigger()
        _CLEANUP_GUARDIANS.pop(str(iso.root), None)
        if not iso.root.exists():
            return {"removed": True, "skipped": "", "root": str(iso.root)}
    marker = iso.marker or (iso.root / _MARKER_NAME)
    try:
        # Keep the owner marker in place for the out-of-sandbox guardian in
        # case a mount namespace makes rmdir of the root itself EBUSY.
        for entry in list(iso.root.iterdir()):
            if entry == marker:
                continue
            if entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(entry)
            else:
                entry.unlink()
        if marker.exists():
            marker_data = marker.read_bytes()
            marker.unlink()
        else:
            marker_data = b""
        os.rmdir(iso.root)
    except OSError as exc:
        # Recreate the marker so the guardian/atexit path can finish cleanup
        # outside the namespace once this process exits.
        try:
            if iso.root.is_dir() and not marker.exists():
                _write_owner_only_file(
                    marker, marker_data.decode("utf-8", "replace"))
        except Exception:
            pass
        return {"removed": False, "skipped": str(exc), "root": str(iso.root)}
    _CLEANUP_GUARDIANS.pop(str(iso.root), None)
    return {"removed": True, "skipped": "", "root": str(iso.root)}


# ---------------------------------------------------------------------------
# OS enforcement: Landlock in-process and bubblewrap/Seatbelt wrappers
# ---------------------------------------------------------------------------

def _apply_landlock_isolated(iso: IsolatedEnvironment) -> None:
    from . import sandbox_linux
    abi = sandbox_linux.landlock_abi_version()
    if abi < 4:
        raise IsolationUnsupportedError(
            "Landlock ABI < 4 cannot deny outbound TCP for --isolated")
    write_roots = _default_write_roots(iso)
    if not write_roots:
        raise IsolationUnsupportedError("isolated run has no allowed writable root")
    read_roots = _isolation_read_roots(iso)
    _check_denied_overlap(iso.denied_paths, read_roots, what="allowed read path")
    aliases = _find_hardlink_aliases(iso.denied_paths, write_roots)
    if aliases:
        alias, original = aliases[0]
        raise IsolationError(
            f"refusing isolated run: hardlink alias {alias} points at "
            f"protected path {original}")
    if not iso.keep:
        _start_cleanup_guardian(iso)
    _start_userns_map_helper()
    try:
        sandbox_linux.apply_landlock(
            write_roots[0], "workspace-write",
            [str(p) for p in write_roots[1:]],
            network=False,
            allowed_loopback_ports=iso.allowed_ports,
            private_tmp=iso.tmp_dir,
            read_roots=read_roots,
            shared_tmp=False,
        )
    except SystemExit as exc:
        raise IsolationBackendError(
            f"Landlock isolation failed to start (exit {exc.code})") from exc
    except OSError as exc:
        raise IsolationBackendError(f"Landlock isolation failed: {exc}") from exc


def _bwrap_isolated_argv(iso: IsolatedEnvironment, target_argv: list[str],
                         *, cwd: Path | None = None) -> list[str]:
    bwrap = shutil.which("bwrap")
    if not bwrap:
        raise IsolationUnsupportedError("bubblewrap (bwrap) is not available")
    write_roots = _default_write_roots(iso)
    if not write_roots:
        raise IsolationUnsupportedError("isolated run has no allowed writable root")
    aliases = _find_hardlink_aliases(iso.denied_paths, write_roots)
    if aliases:
        alias, original = aliases[0]
        raise IsolationError(
            f"refusing isolated run: hardlink alias {alias} points at "
            f"protected path {original}")
    args = [bwrap, "--die-with-parent", "--new-session", "--unshare-pid",
            "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc",
            "--tmpfs", "/tmp"]
    # Re-bind runtime prefixes under /tmp hidden by tmpfs.
    tmp = _real("/tmp")
    for prefix in dict.fromkeys((_real(sys.prefix), _real(sys.base_prefix))):
        if prefix != tmp and _within(prefix, tmp):
            args += ["--ro-bind", str(prefix), str(prefix)]
    if not iso.allowed_ports:
        args.append("--unshare-net")
    else:
        abi = _landlock_abi()
        if abi < 4:
            raise IsolationUnsupportedError(
                "--isolated with allowed loopback ports requires Landlock "
                "ABI v4+ per-port TCP filtering")
    # Writable private root + project + allowlisted resources.
    for p in write_roots:
        args += ["--bind", str(p), str(p)]
    # Hide denied paths (last mount wins).
    for p in iso.denied_paths:
        try:
            if p.is_dir() and not p.is_symlink():
                args += ["--tmpfs", str(p)]
            elif p.is_file() and not p.is_symlink():
                args += ["--ro-bind", "/dev/null", str(p)]
        except OSError:
            continue
    if iso.allowed_ports:
        # Scoped TCP filtering inside bwrap via Landlock net-only wrapper.
        from . import sandbox_linux
        target_argv = sandbox_linux.build_wrapper_argv(
            target_argv, root=write_roots[0], mode="workspace-write",
            extra_rw=[], guarded=(), network=False,
            allowed_loopback_ports=iso.allowed_ports, net_only=True)
    if cwd is not None:
        args += ["--chdir", str(cwd)]
    return args + ["--", *target_argv]


def _seatbelt_profile(iso: IsolatedEnvironment) -> str:
    def q(value: Path) -> str:
        text = str(value).replace("\\", "\\\\").replace('"', '\\"')
        return f'"{text}"'

    lines = ["(version 1)", "(allow default)", "(deny network*)"]
    for p in iso.denied_paths:
        if p.is_dir():
            lines.append(f"(deny file-read* file-write* (subpath {q(p)}))")
        else:
            lines.append(f"(deny file-read* file-write* (literal {q(p)}))")
    lines.append("(deny file-read* (subpath \"/\"))")
    read_roots = _isolation_read_roots(iso)
    for root in read_roots:
        lines.append(f"(allow file-read* (subpath {q(root)}))")
    write_roots = _default_write_roots(iso)
    for root in write_roots:
        lines.append(f"(allow file-read* file-write* (subpath {q(root)}))")
    for p in iso.denied_paths:
        if p.is_dir():
            lines.append(f"(deny file-read* file-write* (subpath {q(p)}))")
        else:
            lines.append(f"(deny file-read* file-write* (literal {q(p)}))")
    lines.append("(allow file-read* file-write* (literal \"/dev/null\") "
                 "(literal \"/dev/urandom\") (literal \"/dev/random\"))")
    return "\n".join(lines)


def wrap_isolated_argv(iso: IsolatedEnvironment, target_argv: list[str],
                       *, cwd: Path | None = None,
                       backend: str | None = None) -> list[str]:
    """OS wrapper prefix for re-executing a process inside ``iso``."""
    backend = backend or iso.backend
    caps = select_backend(MODE_ISOLATED, requested=backend)
    if not caps.native:
        raise IsolationUnsupportedError(f"backend {backend!r} is not native")
    if backend == "bwrap":
        return _bwrap_isolated_argv(iso, target_argv, cwd=cwd)
    if backend == "seatbelt":
        exe = shutil.which("sandbox-exec")
        if not exe:
            raise IsolationUnsupportedError("sandbox-exec is not available")
        return [exe, "-p", _seatbelt_profile(iso), "--", *target_argv]
    if backend == "landlock":
        # Landlock is applied in-process by the child via this module's CLI
        # helper; useful when a caller wants an isolated child process.
        from . import sandbox_linux
        write_roots = _default_write_roots(iso)
        read_roots = _isolation_read_roots(iso)
        _check_denied_overlap(iso.denied_paths, read_roots,
                              what="allowed read path")
        return sandbox_linux.build_wrapper_argv(
            target_argv, root=write_roots[0], mode="workspace-write",
            extra_rw=[p for p in write_roots[1:] if p.exists()],
            guarded=(), network=False,
            allowed_loopback_ports=iso.allowed_ports,
            private_tmp=iso.tmp_dir, read_roots=read_roots,
            shared_tmp=False)
    raise IsolationUnsupportedError(
        f"no native wrapper available for isolated backend {backend!r}")


def wrap_child_argv(argv: list[str], *, root: Path | str | None = None,
                    protected_paths=None, network: bool = False,
                    extra_rw=(),
                    allowed_ports=(),
                    allow_loopback: bool = False,
                    cwd: Path | str | None = None) -> tuple[list[str], str]:
    """Wrap a child command so it cannot access protected paths.

    Returns ``(argv_prefix, detail)``.  Used by :func:`pedacito.sandbox.wrap`
    and available to helpers/SDK callers that spawn child processes directly.
    Raises :class:`IsolationUnsupportedError` when the active mode cannot be
    enforced for children.
    """
    alias_refusal = protected_config_alias_refusal()
    if alias_refusal:
        raise IsolationError(alias_refusal)
    if _ACTIVE_ISO is not None:
        return list(argv), "isolated OS boundary already active (inherited)"
    paths = _dedupe_paths(protected_paths or _PROTECT_STATE.paths)
    if not paths:
        return list(argv), ""
    caps = select_backend(MODE_PROTECT_CONFIG)
    root_path = _real(root) if root is not None else _real(Path.cwd())
    cwd_path = _real(cwd) if cwd is not None else None
    if caps.backend == "bwrap":
        bwrap = shutil.which("bwrap")
        if not bwrap:
            raise IsolationUnsupportedError("bubblewrap is not available")
        args = [bwrap, "--die-with-parent", "--new-session", "--unshare-pid",
                "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc",
                "--tmpfs", "/tmp"]
        tmp = _real("/tmp")
        for prefix in dict.fromkeys((_real(sys.prefix), _real(sys.base_prefix))):
            if prefix != tmp and _within(prefix, tmp):
                args += ["--ro-bind", str(prefix), str(prefix)]
        if not network:
            args.append("--unshare-net")
        bind_roots = [root_path, *[_real(p) for p in extra_rw]]
        for p in bind_roots:
            if p.exists():
                args += ["--bind", str(p), str(p)]
        for p in paths:
            try:
                if p.is_dir() and not p.is_symlink():
                    args += ["--tmpfs", str(p)]
                elif p.is_file() and not p.is_symlink():
                    args += ["--ro-bind", "/dev/null", str(p)]
            except OSError:
                continue
        if cwd_path is not None:
            args += ["--chdir", str(cwd_path)]
        return args + ["--", *argv], (
            "bwrap mount isolation hiding protected configuration")
    if caps.backend == "landlock":
        from . import sandbox_linux
        read_roots = _child_read_roots(root_path, extra_rw, paths)
        private_tmp = _private_child_tmp(root_path, extra_rw)
        prefix = sandbox_linux.build_wrapper_argv(
            argv, root=root_path, mode="workspace-write",
            extra_rw=[root_path, *[_real(p) for p in extra_rw if _real(p).exists()]],
            guarded=(), network=network,
            allowed_loopback_ports=tuple(allowed_ports),
            loopback_only=bool(allow_loopback and not network),
            userns_helper=(_userns_map_helper_name()
                           if (allow_loopback and not network) else ""),
            private_tmp=private_tmp, read_roots=read_roots,
            shared_tmp=False)
        return prefix, (
            "Landlock allowlist excluding protected configuration")
    if caps.backend == "seatbelt":
        exe = shutil.which("sandbox-exec")
        if not exe:
            raise IsolationUnsupportedError("sandbox-exec is not available")
        profile = _seatbelt_child_profile(
            root_path, paths, network, allow_loopback=allow_loopback)
        return [exe, "-p", profile, "--", *argv], (
            "Seatbelt profile denying protected configuration")
    raise IsolationUnsupportedError(
        f"no native backend can enforce protect-config for children "
        f"({caps.backend!r})")


def _child_read_roots(root: Path, extra_rw, protected_paths) -> list[Path]:
    roots = _runtime_read_roots()
    for p in [root, *[_real(x) for x in extra_rw]]:
        if p not in roots:
            roots.append(p)
    # Drop any root that contains/overlaps a protected path; protected paths
    # must remain outside the read allowlist.
    clean: list[Path] = []
    for r in roots:
        if any(_within(protected, r) for protected in protected_paths):
            # If this root contains protected config (e.g. broad home), skip
            # it entirely; narrower runtime roots still cover execution.
            continue
        if any(_within(r, protected) for protected in protected_paths):
            continue
        clean.append(r)
    return clean


def _private_child_tmp(root: Path | None = None,
                       extra_rw=()) -> Path:
    candidates: list[Path] = [Path(p) for p in (extra_rw or ())]
    env_tmp = os.environ.get("TMPDIR") or os.environ.get("TMP") or ""
    if env_tmp:
        candidates.append(Path(env_tmp))
    try:
        candidates.append(_real(tempfile.gettempdir()))
    except Exception:
        pass
    if root is not None:
        candidates.append(Path(root) / ".pedacito" / "tmp")
        candidates.append(Path(root))
    for base in candidates:
        try:
            if not base.is_dir():
                continue
            path = Path(base) / "pedacito-protected-child-tmp"
            path.mkdir(mode=0o700, exist_ok=True)
            if os.name != "nt":
                os.chmod(path, 0o700)
            return path
        except OSError:
            continue
    raise IsolationError("no writable private temp directory for protected child")


def _seatbelt_child_profile(root: Path, paths: tuple[Path, ...],
                            network: bool, *, allow_loopback: bool = False) -> str:
    def q(p: Path) -> str:
        return '"' + str(p).replace("\\", "\\\\").replace('"', '\\"') + '"'
    lines = ["(version 1)", "(allow default)"]
    if not network:
        lines.append("(deny network*)")
        if allow_loopback:
            lines.append('(allow network-outbound (remote tcp "localhost:*"))')
            lines.append('(allow network-bind (local ip "localhost:*"))')
            lines.append('(allow network-inbound (local ip "localhost:*"))')
    lines.append("(deny file-write*)")
    lines.append("(allow file-write* "
                 f"(subpath {q(root)}) (subpath \"/private/tmp\") "
                 f"(subpath \"/private/var/folders\") "
                 "(literal \"/dev/null\") (literal \"/dev/tty\"))")
    for p in paths:
        if p.is_dir():
            lines.append(f"(deny file-read* file-write* (subpath {q(p)}))")
        else:
            lines.append(f"(deny file-read* file-write* (literal {q(p)}))")
    return "\n".join(lines)


def _seatbelt_protect_config_profile(write_roots, protected_paths) -> str:
    """Seatbelt profile for the GUI backend child: writes only allowed roots,
    reads and network stay allowed, protected configuration is write-denied."""
    def q(value) -> str:
        text = str(value).replace("\\", "\\\\").replace('"', '\\"')
        return f'"{text}"'

    roots = _dedupe_paths(write_roots)
    paths = _dedupe_paths(protected_paths)
    lines = ["(version 1)", "(allow default)", "(deny file-write*)"]
    allow = [f"(subpath {q(p)})" for p in roots]
    allow.extend(['(literal "/dev/null")', '(literal "/dev/tty")'])
    lines.append("(allow file-write* " + " ".join(allow) + ")")
    for p in paths:
        try:
            is_dir = p.is_dir() and not p.is_symlink()
        except OSError:
            is_dir = False
        if is_dir:
            lines.append(f"(deny file-write* (subpath {q(p)}))")
        else:
            lines.append(f"(deny file-write* (literal {q(p)}))")
    return "\n".join(lines)


def protect_config_requires_wrapper(backend: str | None = None, *,
                                    env=None) -> bool:
    """True when the selected protect-config backend needs a spawn wrapper."""
    caps = select_backend(MODE_PROTECT_CONFIG, requested=backend, env=env)
    return caps.backend in ("seatbelt", "bwrap")


def wrap_protect_config_argv(target_argv: list[str], *,
                             write_roots=(),
                             protected_paths=None,
                             backend: str | None = None,
                             network: bool = True,
                             cwd: Path | str | None = None
                             ) -> tuple[list[str], str]:
    """Return ``(wrapped_argv, detail)`` for a protect-config backend child.

    Landlock is applied in-process by the child, so its argv is returned
    unchanged.  Seatbelt and bubblewrap cannot restrict an already-running
    process, so the child is wrapped at spawn time with writes restricted to
    ``write_roots`` and protected configuration paths write-denied (reads and
    network remain available to the GUI backend).
    """
    paths = _dedupe_paths(
        protected_paths if protected_paths is not None
        else _PROTECT_STATE.paths)
    if not paths:
        return list(target_argv), ""
    requested_backend = str(backend or "").strip().lower()
    if requested_backend in ("seatbelt", "bwrap"):
        backend_name = requested_backend
    else:
        backend_name = select_backend(
            MODE_PROTECT_CONFIG, requested=backend).backend
    roots = _dedupe_paths(write_roots or (Path.cwd(),))
    if backend_name == "seatbelt":
        exe = shutil.which("sandbox-exec")
        if not exe:
            raise IsolationUnsupportedError("sandbox-exec is not available")
        profile = _seatbelt_protect_config_profile(roots, paths)
        return [exe, "-p", profile, "--", *target_argv], (
            "Seatbelt profile denying writes to protected configuration")
    if backend_name == "bwrap":
        bwrap = shutil.which("bwrap")
        if not bwrap:
            raise IsolationUnsupportedError("bubblewrap (bwrap) is not available")
        args = [bwrap, "--die-with-parent", "--new-session", "--unshare-pid",
                "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc",
                "--tmpfs", "/tmp"]
        tmp = _real("/tmp")
        for prefix in dict.fromkeys((_real(sys.prefix), _real(sys.base_prefix))):
            if prefix != tmp and _within(prefix, tmp):
                args += ["--ro-bind", str(prefix), str(prefix)]
        if not network:
            args.append("--unshare-net")
        for p in roots:
            if p.exists():
                args += ["--bind", str(p), str(p)]
        for p in paths:
            try:
                if p.is_dir() and not p.is_symlink():
                    args += ["--ro-bind", str(p), str(p)]
                elif p.is_file() and not p.is_symlink():
                    args += ["--ro-bind", str(p), str(p)]
            except OSError:
                continue
        if cwd is not None:
            args += ["--chdir", str(cwd)]
        return args + ["--", *target_argv], (
            "bubblewrap read-only bind of protected configuration")
    return list(target_argv), (
        f"{backend_name} enforces protect-config in-process")


# ---------------------------------------------------------------------------
# protected configuration state and owner path
# ---------------------------------------------------------------------------

@dataclass
class _ProtectionState:
    active: bool = False
    paths: tuple[Path, ...] = ()
    dirs: tuple[Path, ...] = ()
    files: tuple[Path, ...] = ()
    inodes: set = field(default_factory=set)


_PROTECT_STATE = _ProtectionState()
_PROTECT_LOCK = threading.RLock()
_OWNER_LOCAL = threading.local()
_OWNER_BROKER = None
_USERNS_HELPER_PROC = None
_USERNS_HELPER_NAME = ""
_USERNS_HELPER_LOCK = threading.Lock()
_USERNS_HELPER_CODE = r'''
import os, socket, sys
fd = int(sys.argv[1]); parent_pid = int(sys.argv[2])
uid = int(sys.argv[3]); gid = int(sys.argv[4])
srv = socket.socket(fileno=fd)
srv.settimeout(0.5)
while os.getppid() == parent_pid:
    try:
        conn, _ = srv.accept()
    except socket.timeout:
        continue
    except OSError:
        break
    try:
        raw = conn.recv(128).decode("ascii").strip()
        cpid = int(raw)
        if cpid <= 0:
            raise ValueError("bad pid")
        try:
            with open(f"/proc/{cpid}/setgroups", "w", encoding="utf-8") as fh:
                fh.write("deny\n")
        except OSError:
            pass
        with open(f"/proc/{cpid}/uid_map", "w", encoding="utf-8") as fh:
            fh.write(f"0 {uid} 1\n")
        with open(f"/proc/{cpid}/gid_map", "w", encoding="utf-8") as fh:
            fh.write(f"0 {gid} 1\n")
        conn.sendall(b"OK")
    except Exception:
        try:
            conn.sendall(b"ERR")
        except Exception:
            pass
    finally:
        try:
            conn.close()
        except Exception:
            pass
'''
_ACTIVE_ISO: IsolatedEnvironment | None = None
_ACTIVE_BACKEND: str = ""
_ISOLATED_ENFORCED = False
_CLI_ENV: IsolatedEnvironment | None = None
_CLI_CLEANED = True


def _path_key(path: Path | str) -> str:
    return os.path.normcase(os.path.normpath(str(path)))


def _candidate_spellings(path: Path | str) -> tuple[Path, Path]:
    text = os.path.expanduser(str(path or "").strip())
    raw = Path(text)
    try:
        resolved = Path(os.path.realpath(raw))
    except (OSError, ValueError, RuntimeError):
        resolved = raw
    return raw, resolved


def configure_protect_config(paths, *, extra_paths=()) -> tuple[Path, ...]:
    """Mark configuration paths protected for this process (no OS apply yet)."""
    raw_paths: list[Path | str] = list(paths or ()) + list(extra_paths or ())
    dirs: list[Path] = []
    files: list[Path] = []
    all_paths: list[Path] = []
    for raw in raw_paths:
        if raw is None:
            continue
        raw_path, resolved = _candidate_spellings(raw)
        for p in (raw_path, resolved):
            if not p or str(p) in ("", "."):
                continue
            exists_dir = False
            try:
                exists_dir = p.is_dir() and not p.is_symlink()
            except OSError:
                exists_dir = False
            if exists_dir:
                if p not in dirs:
                    dirs.append(p)
            else:
                if p not in files:
                    files.append(p)
                    try:
                        bak = Path(str(p) + ".bak")
                        if bak not in files:
                            files.append(bak)
                    except (OSError, ValueError):
                        pass
            if p not in all_paths:
                all_paths.append(p)
    # If a directory is protected, it covers every file under it.
    dirs = [d for d in dirs if not any(
        d != other and _within(d, other) for other in dirs)]
    with _PROTECT_LOCK:
        _PROTECT_STATE.active = bool(all_paths)
        _PROTECT_STATE.paths = tuple(all_paths)
        _PROTECT_STATE.dirs = tuple(dirs)
        _PROTECT_STATE.files = tuple(files)
        _PROTECT_STATE.inodes = set()
        _protected_inodes()
    return tuple(all_paths)


def reset_protect_config() -> None:
    global _OWNER_BROKER
    with _PROTECT_LOCK:
        _PROTECT_STATE.active = False
        _PROTECT_STATE.paths = ()
        _PROTECT_STATE.dirs = ()
        _PROTECT_STATE.files = ()
        _PROTECT_STATE.inodes = set()
    if _OWNER_BROKER is not None:
        try:
            _OWNER_BROKER.close()
        except Exception:
            pass
        _OWNER_BROKER = None
    _stop_userns_map_helper()


def protected_config_paths() -> tuple[Path, ...]:
    return tuple(_PROTECT_STATE.paths)


def _protected_inodes() -> set[tuple[int, int]]:
    # Keep historical inodes too: an owner atomic write replaces config.toml
    # with a new inode while a pre-existing hardlink still references the old
    # one, which must remain protected as an alias.
    inodes: set[tuple[int, int]] = set(_PROTECT_STATE.inodes)
    for f in _PROTECT_STATE.files:
        try:
            st = f.lstat()
        except OSError:
            continue
        if stat.S_ISREG(st.st_mode):
            inodes.add((st.st_dev, st.st_ino))
    for d in _PROTECT_STATE.dirs:
        try:
            count = 0
            for base, _dirs, names in os.walk(d, followlinks=False):
                for name in names:
                    count += 1
                    if count > 5000:
                        break
                    p = Path(base) / name
                    try:
                        st = p.lstat()
                    except OSError:
                        continue
                    if stat.S_ISREG(st.st_mode):
                        inodes.add((st.st_dev, st.st_ino))
                if count > 5000:
                    break
        except OSError:
            continue
    _PROTECT_STATE.inodes = set(inodes)
    return inodes


def is_protected_config_path(path) -> bool:
    """True for the config path, descendants, symlinks and hardlink aliases."""
    if not _PROTECT_STATE.active or path is None:
        return False
    raw, resolved = _candidate_spellings(path)
    for candidate in (raw, resolved):
        try:
            key = _path_key(candidate)
            for protected in _PROTECT_STATE.paths:
                pk = _path_key(protected)
                if key == pk:
                    return True
        except (TypeError, ValueError):
            continue
        for d in _PROTECT_STATE.dirs:
            if _within(candidate, d) or _within(raw, d) or _within(resolved, d):
                return True
    # Follow symlinks / hardlinks: compare existing inodes.
    inodes = _protected_inodes()
    if inodes:
        for candidate in (raw, resolved):
            try:
                st = candidate.lstat()
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode) and (st.st_dev, st.st_ino) in inodes:
                return True
            if stat.S_ISLNK(st.st_mode):
                try:
                    st2 = candidate.stat()
                except OSError:
                    continue
                if stat.S_ISREG(st2.st_mode) and (st2.st_dev, st2.st_ino) in inodes:
                    return True
    # A nonexistent child under a symlinked parent resolves via realpath above.
    return False


def in_owner_config_change() -> bool:
    return int(getattr(_OWNER_LOCAL, "depth", 0) or 0) > 0


@contextmanager
def owner_config_change():
    """Authorized owner settings path (settings UI / trusted CLI command)."""
    depth = int(getattr(_OWNER_LOCAL, "depth", 0) or 0)
    _OWNER_LOCAL.depth = depth + 1
    try:
        yield
    finally:
        _OWNER_LOCAL.depth = depth


def owner_action(fn):
    """Decorator marking a trusted owner-settings entry point."""
    import functools

    @functools.wraps(fn)
    def wrapped(*args, **kwargs):
        with owner_config_change():
            return fn(*args, **kwargs)
    return wrapped


def protected_config_blocked(path) -> bool:
    return is_protected_config_path(path) and not in_owner_config_change()


_PROTECTED_ALIAS_SCAN_LIMIT = 5000


def _protected_config_files_for_alias_check() -> tuple[list[Path], str]:
    """Collect protected config files for the pre-spawn hardlink check.

    Only the configured protected files/dirs are inspected (never a broad
    home/project scan).  Returns ``(paths, error)``; traversal failures and an
    exceeded entry budget return an error so callers fail closed.
    """
    entries: list[Path] = []
    seen: set[str] = set()

    def add(path: Path) -> None:
        try:
            key = _path_key(path)
        except (TypeError, ValueError):
            key = str(path)
        if key not in seen:
            seen.add(key)
            entries.append(path)

    with _PROTECT_LOCK:
        files = tuple(_PROTECT_STATE.files)
        dirs = tuple(_PROTECT_STATE.dirs)
    for path in files:
        add(path)
    for directory in dirs:
        try:
            lst = directory.lstat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            return ([], f"cannot inspect protected configuration directory "
                         f"{directory}: {exc}")
        if stat.S_ISLNK(lst.st_mode):
            # configure_protect_config also records the resolved target; a
            # raw symlinked spelling is not itself a regular protected file.
            continue
        if not stat.S_ISDIR(lst.st_mode):
            add(directory)
            continue
        walk_errors: list[OSError] = []
        count = 0
        for base, _dirs, names in os.walk(
                directory, followlinks=False, onerror=walk_errors.append):
            for name in names:
                count += 1
                if count > _PROTECTED_ALIAS_SCAN_LIMIT:
                    return ([], f"protected configuration directory "
                                 f"{directory} has more than "
                                 f"{_PROTECTED_ALIAS_SCAN_LIMIT} entries; "
                                 "cannot verify hardlink aliases")
                add(Path(base) / name)
        if walk_errors:
            return ([], f"cannot inspect protected configuration directory "
                         f"{directory}: {walk_errors[0]}")
    return entries, ""


def protected_config_alias_refusal() -> str:
    """Refusal when a protected config file has an extra hard link alias.

    Landlock rules are path-based and additive.  A hardlink alias created
    *after* activation inside a writable project root shares the protected
    inode but sits under an allowed path, so a raw child/shell write through
    the alias would mutate the protected configuration.  Pre-existing aliases
    are refused at activation; this check runs immediately before every child
    spawn so post-activation aliases are refused too.  It only stats the
    protected files/dirs and fails closed when verification is impossible.
    """
    with _PROTECT_LOCK:
        if not _PROTECT_STATE.active:
            return ""
    entries, error = _protected_config_files_for_alias_check()
    if error:
        return f"ERROR: refusing child process: {error}."
    for path in entries:
        try:
            st = path.lstat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            return (f"ERROR: refusing child process: cannot verify hard links "
                    f"for protected configuration {path}: {exc}.")
        if stat.S_ISREG(st.st_mode) and st.st_nlink > 1:
            return (
                f"ERROR: refusing child process: protected configuration "
                f"{path} has {st.st_nlink} hard links (an alias was created "
                "after --protect-config activation). Remove the extra alias "
                "before running shell or child processes.")
    return ""


def protected_write_refusal(path, *, verb: str = "write") -> str:
    if not protected_config_blocked(path):
        return ""
    return (
        f"ERROR: refusing {verb} to protected configuration path {path}. "
        "Configuration is protected (--protect-config); agent tools, helpers "
        "and child processes cannot modify it, including symlink/hardlink "
        "aliases. Use the authorized owner settings path instead.")


def protected_read_refusal(path, *, root: Path | str | None = None) -> str:
    if not protected_config_blocked(path):
        return ""
    return (
        f"ERROR: refusing to read protected configuration path {path}. "
        "Configuration is protected (--protect-config); agent tools and "
        "child processes cannot access it.")


# ---------------------------------------------------------------------------
# owner broker: authorized writes out of the OS-denied sandbox
# ---------------------------------------------------------------------------

class _OwnerBroker:
    """Tiny authenticated out-of-sandbox writer for protected settings.

    The parent process keeps the random token in memory (never environment);
    the socketpair is CLOEXEC so agent child processes do not inherit it.
    """

    def __init__(self, allowed: tuple[Path, ...]):
        if not hasattr(os, "fork"):
            raise IsolationUnsupportedError(
                "owner settings broker requires POSIX fork")
        self.parent_sock, self.child_sock = socket.socketpair()
        self.parent_sock.set_inheritable(False)
        self.child_sock.set_inheritable(False)
        self.token = secrets.token_hex(24)
        self.allowed = allowed
        pid = os.fork()
        if pid == 0:
            code = 0
            try:
                self.parent_sock.close()
                _broker_loop(self.child_sock, self.token, self.allowed)
            except BaseException:
                code = 1
            finally:
                try:
                    self.child_sock.close()
                except OSError:
                    pass
                os._exit(code)
        self.child_sock.close()
        self.pid = pid
        self._lock = threading.Lock()
        self._closed = False

    def request(self, path: Path, data: bytes, *, mode: int | None = None) -> None:
        import base64 as _b64
        if self._closed:
            raise ProtectedConfigError("owner settings broker is closed")
        msg = {
            "token": self.token,
            "op": "write",
            "path": str(path),
            "data": _b64.b64encode(data).decode("ascii"),
            "mode": int(mode) if mode is not None else None,
        }
        payload = (json.dumps(msg) + "\n").encode("utf-8")
        with self._lock:
            try:
                self.parent_sock.sendall(payload)
                buf = b""
                while not buf.endswith(b"\n"):
                    chunk = self.parent_sock.recv(4096)
                    if not chunk:
                        break
                    buf += chunk
            except OSError as exc:
                raise ProtectedConfigError(
                    f"owner settings broker failed: {exc}") from exc
        if not buf:
            raise ProtectedConfigError("owner settings broker closed the connection")
        try:
            reply = json.loads(buf.decode("utf-8"))
        except ValueError as exc:
            raise ProtectedConfigError(
                f"owner settings broker returned invalid response: {exc}") from exc
        if not reply.get("ok"):
            raise ProtectedConfigError(
                f"owner settings write refused: {reply.get('error') or 'denied'}")

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self.parent_sock.close()
        except OSError:
            pass
        try:
            os.waitpid(self.pid, 0)
        except (OSError, ChildProcessError):
            pass


def _broker_allowed(path: Path, allowed: tuple[Path, ...]) -> bool:
    for base in allowed:
        try:
            if path == base or _within(path, base):
                return True
        except ValueError:
            continue
    return False


def _broker_loop(sock: socket.socket, token: str,
                 allowed: tuple[Path, ...]) -> None:
    """Serve authenticated atomic writes to protected configuration only."""
    reader = sock.makefile("rb")
    writer = sock.makefile("wb")
    try:
        for raw in reader:
            try:
                msg = json.loads(raw.decode("utf-8"))
            except ValueError:
                writer.write(b'{"ok": false, "error": "invalid request"}\n')
                writer.flush()
                continue
            if not isinstance(msg, dict) or not hmac.compare_digest(
                    str(msg.get("token") or ""), token):
                writer.write(b'{"ok": false, "error": "authentication failed"}\n')
                writer.flush()
                continue
            if msg.get("op") != "write":
                writer.write(b'{"ok": false, "error": "unsupported operation"}\n')
                writer.flush()
                continue
            target = Path(str(msg.get("path") or ""))
            try:
                resolved = _real(target)
            except Exception:
                resolved = target
            # Validate and write strictly against the canonical path inside
            # the protected configuration allowlist.
            if not _broker_allowed(resolved, allowed):
                writer.write(b'{"ok": false, "error": "path is not protected config"}\n')
                writer.flush()
                continue
            if target.is_symlink() or resolved.is_symlink():
                writer.write(b'{"ok": false, "error": "refusing symlinked target"}\n')
                writer.flush()
                continue
            try:
                data = base64.b64decode(str(msg.get("data") or ""))
                mode_raw = msg.get("mode")
                if mode_raw is not None:
                    perm = int(mode_raw)
                elif resolved.exists():
                    perm = stat.S_IMODE(resolved.stat().st_mode)
                else:
                    perm = 0o600
                resolved.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                fd, tmp = tempfile.mkstemp(prefix=resolved.name + ".",
                                           suffix=".broker-tmp",
                                           dir=str(resolved.parent))
                try:
                    with os.fdopen(fd, "wb") as fh:
                        fh.write(data)
                    if os.name != "nt":
                        os.chmod(tmp, perm)
                    from . import fileio as _fileio
                    _fileio._os_replace(tmp, resolved)
                except BaseException:
                    try:
                        os.unlink(tmp)
                    except OSError:
                        pass
                    raise
                writer.write(b'{"ok": true}\n')
                writer.flush()
            except Exception as exc:
                err = json.dumps({"ok": False, "error": str(exc)})
                writer.write((err + "\n").encode("utf-8"))
                writer.flush()
    finally:
        try:
            writer.flush()
        except Exception:
            pass
        try:
            reader.close()
        except Exception:
            pass
        try:
            writer.close()
        except Exception:
            pass


def _start_owner_broker(paths: tuple[Path, ...]) -> _OwnerBroker:
    global _OWNER_BROKER
    if _OWNER_BROKER is not None:
        return _OWNER_BROKER
    broker = _OwnerBroker(paths)
    _OWNER_BROKER = broker
    return broker


def owner_write_bytes(path: Path | str, data: bytes, *,
                      mode: int | None = None) -> None:
    """Write through the owner path (broker when sandboxed, else direct)."""
    p = Path(path)
    broker = _OWNER_BROKER
    if broker is not None and is_protected_config_path(p):
        broker.request(p, data, mode=mode)
        return
    _write_bytes_direct(p, data, mode=mode)


def _write_bytes_direct(p: Path, data: bytes, *, mode: int | None = None) -> None:
    if mode is not None:
        perm = int(mode)
    else:
        try:
            perm = stat.S_IMODE(p.stat().st_mode)
        except OSError:
            perm = 0o600
    p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(prefix=p.name + ".", suffix=".owner-tmp",
                               dir=str(p.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        if os.name != "nt":
            os.chmod(tmp, perm)
        from . import fileio as _fileio
        _fileio._os_replace(tmp, p)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def before_file_write(path, data: bytes, *, mode: int | None = None) -> bool:
    """Fileio hook: return True when the write was handled by the owner path."""
    if not _PROTECT_STATE.active:
        return False
    if not is_protected_config_path(path):
        return False
    if not in_owner_config_change():
        raise ProtectedConfigError(
            protected_write_refusal(path).removeprefix("ERROR: "))
    owner_write_bytes(path, data, mode=mode)
    return True


def guard_config_write(path, *, verb: str = "write") -> None:
    """Raise ProtectedConfigError for an unauthorized protected-path write."""
    if not protected_config_blocked(path):
        return
    raise ProtectedConfigError(protected_write_refusal(path, verb=verb)
                               .removeprefix("ERROR: "))


# ---------------------------------------------------------------------------
# activation, after-parse enforcement and CLI lifecycle
# ---------------------------------------------------------------------------

def _filter_write_roots(roots, protected_paths: tuple[Path, ...]
                        ) -> tuple[Path, ...]:
    out: list[Path] = []
    for raw in roots:
        p = _real(raw)
        if any(_within(protected, p) or _within(p, protected)
               for protected in protected_paths):
            continue
        if not p.exists():
            continue
        if p not in out:
            out.append(p)
    return tuple(out)


def _start_userns_map_helper() -> None:
    """Start a tiny pre-Landlock helper for nested loopback netns maps.

    Once the parent process applies Landlock (--protect-config), its children
    inherit the write allowlist and can no longer write their own
    /proc/self/uid_map. A helper spawned just BEFORE the parent restriction
    can write the 1:1 uid/gid map for a child after the child unshares its
    user+network namespace, enabling loopback-only sockets without weakening
    the protection boundary.
    """
    global _USERNS_HELPER_PROC, _USERNS_HELPER_NAME
    if not _is_linux():
        return
    with _USERNS_HELPER_LOCK:
        proc = _USERNS_HELPER_PROC
        if proc is not None and proc.poll() is None:
            return
        _USERNS_HELPER_PROC = None
        _USERNS_HELPER_NAME = ""
        srv = None
        try:
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            name = (f"pedacito-userns-{os.getpid()}-{secrets.token_hex(6)}")
            srv.bind("\0" + name)
            srv.listen(16)
            srv.set_inheritable(True)
            child = subprocess.Popen(
                [sys.executable, "-c", _USERNS_HELPER_CODE,
                 str(srv.fileno()), str(os.getpid()),
                 str(os.getuid()), str(os.getgid())],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                pass_fds=(srv.fileno(),), close_fds=True,
                start_new_session=True)
        except Exception:
            if srv is not None:
                try:
                    srv.close()
                except Exception:
                    pass
            return
        finally:
            if srv is not None:
                try:
                    srv.close()
                except Exception:
                    pass
        _USERNS_HELPER_PROC = child
        _USERNS_HELPER_NAME = name


def _userns_map_helper_name() -> str:
    proc = _USERNS_HELPER_PROC
    if proc is None or proc.poll() is not None:
        return ""
    return str(_USERNS_HELPER_NAME or "")


def _stop_userns_map_helper() -> None:
    global _USERNS_HELPER_PROC, _USERNS_HELPER_NAME
    with _USERNS_HELPER_LOCK:
        proc = _USERNS_HELPER_PROC
        _USERNS_HELPER_PROC = None
        _USERNS_HELPER_NAME = ""
    if proc is not None:
        try:
            proc.terminate()
            proc.wait(timeout=2)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass


def _apply_landlock_protect_config(protected_paths: tuple[Path, ...],
                                   write_roots: tuple[Path, ...]) -> None:
    from . import sandbox_linux
    if sandbox_linux.landlock_abi_version() < 1:
        raise IsolationUnsupportedError(
            "Landlock is required for OS-enforced --protect-config on this host")
    if not write_roots:
        raise IsolationUnsupportedError(
            "--protect-config needs at least one non-protected writable root")
    for root in write_roots:
        for blocked in protected_paths:
            if _within(blocked, root) or _within(root, blocked):
                raise IsolationUnsupportedError(
                    f"protected configuration {blocked} overlaps writable root "
                    f"{root}; Landlock cannot deny a subpath of a writable root")
    _start_userns_map_helper()
    try:
        sandbox_linux.apply_landlock(
            write_roots[0], "workspace-write",
            [str(p) for p in write_roots[1:]],
            network=True,
            private_tmp=None,
            read_roots=None,
            shared_tmp=False,
        )
    except SystemExit as exc:
        raise IsolationBackendError(
            f"Landlock protect-config failed to start (exit {exc.code})") from exc
    except OSError as exc:
        raise IsolationBackendError(f"Landlock protect-config failed: {exc}") from exc


def _refuse_protected_hardlinks(paths: tuple[Path, ...]) -> None:
    """Refuse OS-enforced protect-config when a protected file has aliases.

    A pre-existing hardlink inside a writable root shares the protected
    inode while sitting under an allowed Landlock path, so a raw OS write via
    that alias would mutate the protected configuration. Landlock starts as
    deny-write in this process and cannot retroactively remove such an alias;
    fail closed and require the owner to remove the extra link first. Aliases
    created after activation are checked immediately before each child spawn
    by :func:`protected_config_alias_refusal`.
    """
    for path in _denied_files(paths):
        try:
            st = path.lstat()
        except OSError:
            continue
        if stat.S_ISREG(st.st_mode) and st.st_nlink > 1:
            raise IsolationError(
                f"protected configuration {path} has {st.st_nlink} hard links; "
                "refusing OS-enforced --protect-config until extra aliases "
                "are removed")


def _harden_protected_settings(paths: tuple[Path, ...]) -> None:
    """Keep protected settings owner-only (0700 dirs / 0600 files)."""
    uid = _owner_uid()
    for raw in paths:
        p = Path(raw)
        try:
            if p.is_symlink() or not p.exists():
                continue
            st = p.lstat()
            if uid >= 0 and getattr(st, "st_uid", uid) != uid:
                raise IsolationError(
                    f"protected configuration {p} is owned by uid {st.st_uid}")
            if stat.S_ISDIR(st.st_mode):
                if os.name != "nt" and (stat.S_IMODE(st.st_mode) & 0o077):
                    os.chmod(p, 0o700)
                try:
                    entries = list(p.iterdir())
                except OSError:
                    entries = []
                for child in entries:
                    try:
                        if child.is_symlink() or not child.is_file():
                            continue
                        cst = child.lstat()
                        if uid >= 0 and getattr(cst, "st_uid", uid) != uid:
                            continue
                        if os.name != "nt" and (stat.S_IMODE(cst.st_mode) & 0o077):
                            os.chmod(child, 0o600)
                    except OSError:
                        continue
            elif stat.S_ISREG(st.st_mode):
                if os.name != "nt" and (stat.S_IMODE(st.st_mode) & 0o077):
                    os.chmod(p, 0o600)
        except IsolationError:
            raise
        except OSError:
            continue


def _protect_config_tmp_dir(protected: tuple[Path, ...]) -> Path | None:
    """The active instance's writable tmp dir for Landlock protect-config.

    Landlock is applied with ``shared_tmp=False``, so the host ``/tmp`` is not
    writable after activation.  Exporting TMPDIR/TEMP/TMP to an allow-listed
    per-instance directory keeps ``tempfile.gettempdir()`` and any tool that
    creates temporary files working even under a bare environment without a
    pre-set TMPDIR/TEMP/TMP.  Returns ``None`` when the directory overlaps a
    protected path (never widen a protected boundary) or cannot be created.
    """
    try:
        ident = instances.frozen_identity()
        if ident is None:
            ident = instances.get_instance_identity()
        tmp = _real(ident.tmp_dir)
    except Exception:
        return None
    if any(_within(protected, tmp) or _within(tmp, protected)
           for protected in protected):
        return None
    try:
        if not tmp.exists():
            tmp.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not tmp.is_dir():
            return None
        if os.name != "nt":
            os.chmod(tmp, 0o700)
    except OSError:
        return None
    return tmp


def _export_protect_config_tmp_env(tmp_dir: Path) -> None:
    """Point the process temp-dir env at the Landlock-allowlisted tmp dir."""
    value = str(tmp_dir)
    for name in ("TMPDIR", "TEMP", "TMP"):
        os.environ[name] = value
    # `tempfile` caches the first resolved directory; clear it so a process
    # that called gettempdir() before activation picks up the writable path.
    try:
        tempfile.tempdir = None
    except Exception:
        pass


def activate_protect_config(paths, *, apply_os: bool = False,
                            write_roots=(),
                            backend: str | None = None) -> dict:
    """Activate protected-configuration guards.

    ``apply_os=True`` additionally establishes the OS write boundary and the
    authenticated owner broker (used by the CLI).  In-process library callers
    may leave it False so the irreversible kernel boundary is only applied by
    the owning process.

    When Landlock protect-config activates (``shared_tmp=False``), the active
    instance's ``tmp_dir`` is created/added to the writable allowlist and
    ``TMPDIR``/``TEMP``/``TMP`` are exported to it so temp files keep working
    without ever making the protected configuration writable.
    """
    global _OWNER_BROKER
    protected = configure_protect_config(paths)
    if not protected:
        return {"active": False, "paths": [], "backend": "", "os_enforced": False}
    caps = select_backend(MODE_PROTECT_CONFIG, requested=backend)
    info = {"active": True, "paths": [str(p) for p in protected],
            "backend": caps.backend, "os_enforced": False}
    if apply_os:
        _refuse_protected_hardlinks(protected)
        _harden_protected_settings(protected)
    if not apply_os:
        return info
    if is_protect_config_wrapped():
        # An external sandbox-exec/bwrap wrapper already established the OS
        # boundary at spawn time; keep the logical protected paths and
        # in-process guards without trying to re-apply a backend.
        tmp = _protect_config_tmp_dir(protected)
        if tmp is not None:
            _export_protect_config_tmp_env(tmp)
            info["tmp_dir"] = str(tmp)
        info["os_enforced"] = True
        info["wrapped"] = True
        return info
    if caps.backend == "landlock":
        protect_tmp = _protect_config_tmp_dir(protected)
        raw_roots = list(write_roots or (Path.cwd(),))
        if protect_tmp is not None:
            raw_roots.append(protect_tmp)
        roots = _filter_write_roots(raw_roots, protected)
        if not roots:
            raise IsolationUnsupportedError(
                "no writable root remains outside the protected configuration")
        broker = _start_owner_broker(protected)
        try:
            _apply_landlock_protect_config(protected, roots)
        except Exception:
            broker.close()
            _OWNER_BROKER = None
            raise
        if protect_tmp is not None and protect_tmp in roots:
            _export_protect_config_tmp_env(protect_tmp)
            info["tmp_dir"] = str(protect_tmp)
        info["os_enforced"] = True
    elif caps.backend == "bwrap":
        # Parent write denial is applied by wrapping children and by the
        # in-process guards; bwrap itself cannot restrict this already-running
        # parent process.  Landlock was unavailable, so refuse rather than
        # overstate OS enforcement.
        raise IsolationUnsupportedError(
            "OS-enforced --protect-config requires Landlock on this host "
            "(bubblewrap-only cannot restrict the already-running parent)")
    elif caps.backend == "seatbelt":
        raise IsolationUnsupportedError(
            "OS-enforced --protect-config on macOS requires the "
            "sandbox-exec split GUI backend wrapper")
    else:
        raise IsolationUnsupportedError(
            f"backend {caps.backend!r} does not support OS-enforced "
            "--protect-config")
    return info


def enforce_isolated(iso: IsolatedEnvironment, *, project_roots=(),
                     env=None, backend: str | None = None) -> dict:
    """Establish the OS boundary for ``iso`` in this process (or re-exec)."""
    global _ACTIVE_ISO, _ACTIVE_BACKEND, _ISOLATED_ENFORCED
    if project_roots:
        iso.project_roots = _dedupe_paths([*iso.project_roots, *project_roots])
    caps = select_backend(MODE_ISOLATED, requested=backend or iso.backend)
    if not caps.native:
        raise IsolationUnsupportedError(
            f"isolation backend {caps.backend!r} is not native")
    verify_owner_only_paths(iso)
    env_map = env if env is not None else os.environ
    # If a bwrap/seatbelt child already has the namespace, mark active without
    # applying a second boundary.
    child = str(env_map.get(ENV_ISOLATION_CHILD, "")).strip().lower() in (
        "1", "true", "yes", "on")
    child_backend = str(
        env_map.get(ENV_ISOLATION_BACKEND, "")).strip().lower()
    if child and child_backend in ("bwrap", "seatbelt"):
        _ACTIVE_ISO = iso
        _ACTIVE_BACKEND = child_backend
        _ISOLATED_ENFORCED = True
        return {"isolated": True, "backend": child_backend,
                "os_enforced": True, "reexec": False}
    if caps.backend == "landlock":
        _apply_landlock_isolated(iso)
        _ACTIVE_ISO = iso
        _ACTIVE_BACKEND = "landlock"
        _ISOLATED_ENFORCED = True
        return {"isolated": True, "backend": "landlock", "os_enforced": True,
                "reexec": False}
    if caps.backend in ("bwrap", "seatbelt"):
        write_roots = _default_write_roots(iso)
        aliases = _find_hardlink_aliases(iso.denied_paths, write_roots)
        if aliases:
            alias, original = aliases[0]
            raise IsolationError(
                f"refusing isolated run: hardlink alias {alias} points at "
                f"protected path {original}")
        if not iso.keep:
            _start_cleanup_guardian(iso)
        return {"isolated": True, "backend": caps.backend,
                "os_enforced": False, "reexec": True}
    raise IsolationUnsupportedError(
        f"backend {caps.backend!r} cannot enforce --isolated")


def reexec_isolated(iso: IsolatedEnvironment, target_argv: list[str], *,
                    env=None, cwd: Path | str | None = None) -> None:
    """Replace this process with one inside the selected native boundary."""
    env_map = dict(os.environ if env is None else env)
    env_map = sanitized_environment(
        {k: v for k, v in env_map.items() if not k.startswith("PEDACITO_ISOLATION_")},
        iso)
    env_map[ENV_ISOLATION_CHILD] = "1"
    if iso.environment.get(ENV_PROTECT_CONFIG) == "1":
        env_map[ENV_PROTECT_CONFIG] = "1"
    # Preserve allowlist inputs for child? Already applied to env project
    # roots/marker; do not re-expose arbitrary allow paths.
    guardian = _CLEANUP_GUARDIANS.get(str(iso.root))
    if guardian is not None:
        guardian.detach()
    args = wrap_isolated_argv(iso, target_argv, cwd=cwd, backend=iso.backend)
    try:
        os.execvpe(args[0], args, env_map)
    except OSError as exc:
        raise IsolationBackendError(
            f"failed to start isolated backend {iso.backend!r}: {exc}") from exc


def begin_isolated_cli(argv=None, *, env=None,
                       backend: str | None = None,
                       instance_name: str | None = None
                       ) -> IsolatedEnvironment | None:
    """Prepare (or reattach to) isolated CLI state before config/parser."""
    global _CLI_ENV, _CLI_CLEANED
    env_map = dict(os.environ if env is None else env)
    existing = load_isolated_from_env(env_map)
    if existing is not None:
        _CLI_ENV = existing
        _CLI_CLEANED = False
        atexit.register(finish_cli_isolation)
        return existing
    env_instance = str(env_map.get(instances.ENV_INSTANCE) or "")
    if env_instance:
        instances.validate_instance_name(env_instance)
    if instance_name:
        instances.validate_instance_name(instance_name)
        # Unknown names never silently fall back or get invented in isolated
        # mode; an existing named/synthetic instance must resolve first.
        instances.resolve_instance(instance_name, env=env_map)
    roots = _guess_project_roots(argv, env=env_map)
    iso = create_isolated_environment(project_roots=roots, env=env_map,
                                      backend=backend,
                                      instance_name=instance_name)
    apply_isolated_environment(iso)
    _CLI_ENV = iso
    _CLI_CLEANED = False
    atexit.register(finish_cli_isolation)
    return iso


def enforce_after_parse(args, raw_argv, *, isolated_env=None,
                        protect_config: bool = False,
                        env=None) -> dict:
    """Verify/prepare OS boundaries once CLI args are known."""
    global _CLI_ENV, _ACTIVE_ISO, _ACTIVE_BACKEND, _ISOLATED_ENFORCED
    result: dict = {"isolated": False, "protect_config": False}
    env_map = dict(os.environ if env is None else env)
    iso = isolated_env or _CLI_ENV
    if iso is None and str(env_map.get(ENV_ISOLATED, "")) in ("1", "true", "yes", "on"):
        iso = load_isolated_from_env(env_map)
        _CLI_ENV = iso
    protect_requested = bool(protect_config) or _env_flag(
        ENV_PROTECT_CONFIG, env_map)
    prebound_gui = False
    try:
        if iso is not None:
            roots = _project_roots_from_args(args)
            if roots:
                iso.project_roots = _dedupe_paths([*iso.project_roots, *roots])
            for root in _explicit_project_roots(args, raw_argv):
                enforce_external_bootstrap(root, mode=MODE_ISOLATED)
            if getattr(args, "cmd", None) == "gui":
                caps_iso = select_backend(MODE_ISOLATED, requested=iso.backend,
                                          env=env_map)
                child = str(env_map.get(ENV_ISOLATION_CHILD, "")).strip().lower() in (
                    "1", "true", "yes", "on")
                if caps_iso.backend == "landlock" or child:
                    from .gui import server as _gui_server
                    _gui_server.prebind_server(int(getattr(args, "port", 0) or 0))
                    prebound_gui = True
            # Rebuild sanitized env with updated project roots? env unaffected.
            info = enforce_isolated(iso, project_roots=(), env=env_map)
            result["isolated"] = True
            result["isolation"] = info
            if info.get("reexec"):
                if protect_requested:
                    iso.environment[ENV_PROTECT_CONFIG] = "1"
                target = [sys.executable, "-m", "pedacito", *[str(a) for a in raw_argv]]
                reexec_isolated(iso, target, env=env_map, cwd=os.getcwd())
        if protect_requested:
            try:
                ident = instances.frozen_identity()
                if ident is None:
                    ident = instances.get_instance_identity()
                for root in _explicit_project_roots(args, raw_argv):
                    enforce_external_bootstrap(root, mode=MODE_PROTECT_CONFIG)
                if defer_protect_config_for_split_gui(
                        args, protect_config=protect_requested, env=env_map,
                        isolated=iso is not None):
                    # Thin unconfined GUI shell: validate the backend exists
                    # now, but leave logical configuration and OS confinement
                    # to the spawned backend child (never configure this parent
                    # so QtWebEngine keeps its Chromium sandbox intact and the
                    # native-desktop refusal sees no active protected paths).
                    select_backend(MODE_PROTECT_CONFIG, env=env_map)
                    result["protect_config"] = True
                    result["protect_config_deferred"] = True
                    result["split_protect_config"] = True
                    return result
                extra = [ident.config_dir, ident.user_config, ident.themes_file]
                explicit = getattr(args, "config", None)
                if explicit:
                    extra.append(Path(str(explicit)).expanduser())
                paths = configure_protect_config(extra)
                result["protect_config"] = True
                result["protected_paths"] = [str(p) for p in paths]
                # Ensure non-protected per-instance runtime dirs exist before
                # `_filter_write_roots` builds the Landlock write allowlist, so a
                # fresh absent `$XDG_STATE_HOME/pedacito` never makes `leases` fail.
                runtime_dirs = [
                    ident.state_dir, ident.cache_dir, ident.logs_dir,
                    ident.locks_dir, ident.sockets_dir, ident.workers_dir,
                    ident.tmp_dir,
                ]
                for rt_dir in runtime_dirs:
                    rp = _real(rt_dir)
                    if any(_within(protected, rp) or _within(rp, protected)
                           for protected in paths):
                        continue
                    if not rp.exists():
                        try:
                            rp.mkdir(parents=True, exist_ok=True, mode=0o700)
                        except OSError:
                            pass
                # OS-enforced parent write denial + owner broker.  Keep writable
                # roots for the project/state, never the config dir.  This also
                # applies when --isolated is active: the isolated private tree and
                # its mounted root must not leave protected config writable.
                project_roots = _project_roots_from_args(args)
                cwd = _real(os.getcwd())
                if not project_roots and not _looks_like_pedacito_source(cwd):
                    project_roots = (cwd,)
                write_roots = [
                    *project_roots,
                    ident.state_dir, ident.cache_dir, ident.logs_dir,
                    ident.locks_dir, ident.sockets_dir, ident.workers_dir,
                    ident.tmp_dir,
                ]
                if iso is not None:
                    write_roots.extend([
                        *iso.project_roots, *iso.allowed_paths,
                        iso.home, iso.state_dir, iso.cache_dir, iso.data_dir,
                        iso.tmp_dir, iso.logs_dir, iso.instances_dir,
                    ])
                roots = _filter_write_roots(write_roots, paths)
                if not roots:
                    roots = _filter_write_roots((cwd,), paths)
                protect_backend = None
                protect_env = env_map
                if iso is not None:
                    # In an isolated child ENV_ISOLATION_BACKEND records the
                    # isolation backend (e.g. bwrap), which need not support
                    # protect-config; select the parent-boundary backend normally.
                    protect_env = {k: v for k, v in env_map.items()
                                   if k != ENV_ISOLATION_BACKEND}
                caps_protect = select_backend(
                    MODE_PROTECT_CONFIG, env=protect_env)
                if iso is not None:
                    protect_backend = caps_protect.backend
                if (caps_protect.backend in ("seatbelt", "bwrap")
                        and not is_protect_config_wrapped(env_map)):
                    # Seatbelt/bubblewrap cannot restrict this running process;
                    # re-exec under the wrapper, marking the child so it applies
                    # only the logical protected paths/in-process guards.
                    target = [sys.executable, "-m", "pedacito",
                              *[str(a) for a in raw_argv]]
                    wrapped_argv, _detail = wrap_protect_config_argv(
                        target, write_roots=roots, protected_paths=paths,
                        backend=caps_protect.backend, network=True,
                        cwd=os.getcwd())
                    exec_env = dict(env_map)
                    exec_env[ENV_PROTECT_CONFIG] = "1"
                    exec_env[ENV_PROTECT_CONFIG_WRAPPED] = "1"
                    try:
                        selected = (instances.frozen_identity()
                                    or instances.get_instance_identity())
                        if selected.kind == "named":
                            exec_env[instances.ENV_INSTANCE] = selected.name
                    except Exception:
                        pass
                    try:
                        os.execvpe(wrapped_argv[0], wrapped_argv, exec_env)
                    except OSError as exc:
                        raise IsolationBackendError(
                            "failed to start protect-config backend "
                            f"{caps_protect.backend!r}: {exc}") from exc
                info = activate_protect_config(
                    paths, apply_os=True, write_roots=roots,
                    backend=protect_backend)
                result["protection"] = info
            except IsolationError:
                raise
    except Exception:
        if prebound_gui:
            try:
                from .gui import server as _gui_server
                _gui_server.close_prebound_server()
            except Exception:
                pass
        raise
    return result


def finish_cli_isolation() -> dict:
    """Close the owner broker and clean the disposable isolated tree."""
    global _CLI_ENV, _CLI_CLEANED, _OWNER_BROKER
    report: dict = {"cleaned": True}
    if _OWNER_BROKER is not None:
        try:
            _OWNER_BROKER.close()
        except Exception:
            pass
        _OWNER_BROKER = None
    if _CLI_ENV is not None and not _CLI_CLEANED:
        _CLI_CLEANED = True
        report["isolation"] = cleanup_isolated_environment(_CLI_ENV)
        _CLI_ENV = None
    return report


def reset_isolation_state(*, cleanup: bool = True) -> None:
    """Reset process-local isolation state (tests / reload helper)."""
    global _ACTIVE_ISO, _ACTIVE_BACKEND, _ISOLATED_ENFORCED, _CLI_ENV, _CLI_CLEANED
    if cleanup:
        finish_cli_isolation()
    for guardian in list(_CLEANUP_GUARDIANS.values()):
        try:
            guardian.trigger()
        except Exception:
            pass
    _CLEANUP_GUARDIANS.clear()
    reset_protect_config()
    _ACTIVE_ISO = None
    _ACTIVE_BACKEND = ""
    _ISOLATED_ENFORCED = False
    _CLI_ENV = None
    _CLI_CLEANED = True


def active_isolated_environment() -> IsolatedEnvironment | None:
    return _ACTIVE_ISO or _CLI_ENV


def isolation_enforced() -> bool:
    return bool(_ISOLATED_ENFORCED)


__all__ = [
    "BackendCapabilities",
    "BootstrapGuardError",
    "ENV_ISOLATE_ALLOW_PATHS",
    "ENV_ISOLATE_ALLOW_PORTS",
    "ENV_ISOLATE_KEEP",
    "ENV_ISOLATED",
    "ENV_GUI_BACKEND",
    "ENV_ISOLATION_BACKEND",
    "ENV_ISOLATION_CHILD",
    "ENV_ISOLATION_ROOT",
    "ENV_PROTECT_CONFIG",
    "ENV_PROTECT_CONFIG_WRAPPED",
    "ISOLATED_ENV_ALLOWLIST",
    "IsolatedEnvironment",
    "IsolationBackendError",
    "IsolationError",
    "IsolationUnsupportedError",
    "MODE_ISOLATED",
    "MODE_PROTECT_CONFIG",
    "ProtectedConfigError",
    "activate_protect_config",
    "active_isolated_environment",
    "apply_isolated_environment",
    "arm_parent_death_signal",
    "available_backends",
    "backend_capabilities",
    "before_file_write",
    "begin_isolated_cli",
    "cleanup_isolated_environment",
    "configure_protect_config",
    "create_isolated_environment",
    "defer_protect_config_for_split_gui",
    "enforce_after_parse",
    "enforce_external_bootstrap",
    "enforce_isolated",
    "extract_isolation_flags",
    "finish_cli_isolation",
    "guard_config_write",
    "in_owner_config_change",
    "is_gui_backend_process",
    "is_protect_config_wrapped",
    "is_protected_config_path",
    "isolation_enforced",
    "isolation_status",
    "load_isolated_from_env",
    "owner_action",
    "owner_config_change",
    "owner_write_bytes",
    "protected_config_alias_refusal",
    "protected_config_blocked",
    "protected_config_paths",
    "protected_read_refusal",
    "protected_write_refusal",
    "process_group_spawn_kwargs",
    "protect_config_requires_wrapper",
    "reexec_isolated",
    "reset_backend_cache",
    "reset_isolation_state",
    "reset_protect_config",
    "sanitized_environment",
    "select_backend",
    "split_gui_protect_config_plan",
    "split_gui_protect_config_supported",
    "supported_modes",
    "terminate_process_group",
    "verify_owner_only_paths",
    "wrap_child_argv",
    "wrap_isolated_argv",
    "wrap_protect_config_argv",
]
