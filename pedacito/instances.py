"""Named, temporary and personal runtime instance identities.

This module is the single, stdlib-only source of truth for Pedacito's runtime
instance identity and filesystem resolver.  It deliberately imports neither
``pedacito.config`` nor ``logging``: callers resolve and freeze one immutable
:class:`InstanceIdentity` *before* config loading, path constants or logging
are initialised.

Layout contract (schema version 1)
----------------------------------
Personal (no instance selected, the default and fully backwards compatible):
    config_dir  = $XDG_CONFIG_HOME/pedacito (or ~/.config/pedacito; APPDATA)
    config.toml = config_dir/config.toml
    state_dir   = $XDG_STATE_HOME/pedacito (or ~/.local/state/pedacito;
                  LOCALAPPDATA on Windows)
    cache_dir   = config_dir (existing user caches keep their legacy home)
    browser_data_dir = cache_dir/browser (embedded native shell profile only;
                  Tier-2 system-browser profiles remain user-owned)
    locks/sockets/workers/tmp/logs = state_dir/<category>
    project state = <project>/.pedacito (unchanged)

Named / temporary instance (``PEDACITO_INSTANCES_DIR`` or
``<personal-state>/instances``):
    <instances_dir>/<name>/instance.json     0600 manifest, schema_version=1
    <root>/config/  state/  cache/  logs/     persistent instance data
    <root>/locks/   sockets/  workers/  tmp/  ephemeral resources
    config_dir = root/config, state_dir = root/state, cache_dir = root/cache
    project state/cache = <project>/.pedacito/instances/<name>
    keyring_service = "pedacito.instance.<name>" (personal: "pedacito")

Import-time path surface inventory (for downstream slices 08b/08c/08d):

``PATH_SURFACES`` records every category this identity resolver must cover:
config/paths.py constants, lightweight CLI dispatch, settings, user state,
project caches (``pedacito/index.py:state_dir``), credentials (config
``[credentials]`` + keyring service), locks (``run.lock``, leases), sockets
(daemon discovery / loopback server), and workers (background processes and
subagent runs).
"""

from __future__ import annotations

import errno
import json
import os
import re
import secrets
import shutil
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

SCHEMA_VERSION = 1
MANIFEST_NAME = "instance.json"
INSTANCES_DIRNAME = "instances"
ENV_INSTANCE = "PEDACITO_INSTANCE"
ENV_INSTANCES_DIR = "PEDACITO_INSTANCES_DIR"
DEFAULT_INSTANCE_NAME = "default"
KEYRING_SERVICE = "pedacito"

_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_RESERVED_NAMES = frozenset({
    "default", "personal", "instance", "instances", "temp", "temporary",
    # Windows device names (case-insensitive check against first component).
    "con", "prn", "aux", "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
})

_SUBDIRS = (
    ("config", "config_dir"),
    ("state", "state_dir"),
    ("cache", "cache_dir"),
    ("locks", "locks_dir"),
    ("sockets", "sockets_dir"),
    ("workers", "workers_dir"),
    ("tmp", "tmp_dir"),
    ("logs", "logs_dir"),
)

#: Inventory of path surfaces the frozen identity resolver is responsible for.
PATH_SURFACES = {
    "config_paths": {
        "modules": ("pedacito/config/paths.py",),
        "resolver": "InstanceIdentity.config_dir / state_dir / user_config",
        "note": "USER_CONFIG, USER_THEMES, USER_STATE_DIR, user_config_dir()",
    },
    "cli_dispatch": {
        "modules": ("pedacito/cli/dispatch.py", "pedacito/cli/common.py"),
        "resolver": "freeze_for_cli() / active_instance_for_paths()",
        "note": "lightweight language/config path lookup before parser load",
    },
    "settings": {
        "modules": ("pedacito/gui/settings_api.py", "pedacito/config/templates.py",
                    "pedacito/model_catalog.py", "pedacito/providers.py"),
        "resolver": "InstanceIdentity.config_dir",
        "note": "settings, themes, model cards/catalogs, trust and user prompts",
    },
    "browser_data": {
        "modules": ("pedacito/gui/desktop.py",),
        "resolver": "InstanceIdentity.browser_data_dir",
        "note": "app-managed embedded QtWebEngine storage/cache profile; "
                "system browsers keep their own user-owned profiles",
    },
    "state": {
        "modules": ("pedacito/daemon.py", "pedacito/session_store.py",
                    "pedacito/scheduler.py", "pedacito/leases.py",
                    "pedacito/external_backups.py", "pedacito/registry.py"),
        "resolver": "InstanceIdentity.state_dir / logs_dir",
        "note": "USER_STATE_DIR, global sessions, daemon discovery, leases",
    },
    "project_caches": {
        "modules": ("pedacito/index.py", "pedacito/checkpoints.py",
                    "pedacito/processes.py", "pedacito/campaign_journal.py"),
        "resolver": "InstanceIdentity.project_state_dir(root)",
        "note": "legacy <root>/.pedacito for personal; isolated subtree for named",
    },
    "credentials": {
        "modules": ("pedacito/secrets_store.py", "pedacito/security.py",
                    "pedacito/config/loader.py"),
        "resolver": "InstanceIdentity.keyring_service / config_dir",
        "note": "[credentials.<id>] remains user-only and per-instance",
    },
    "locks": {
        "modules": ("pedacito/leases.py", "pedacito/workspace.py",
                    "pedacito/fileio.py"),
        "resolver": "InstanceIdentity.locks_dir / project_state_dir(root)",
        "note": "GPU lease records, run.lock, cross-process atomic locks",
    },
    "sockets": {
        "modules": ("pedacito/daemon.py", "pedacito/local_server.py",
                    "pedacito/remote_server.py"),
        "resolver": "InstanceIdentity.sockets_dir / state_dir",
        "note": "loopback daemon discovery (daemon.json) and sockets",
    },
    "workers": {
        "modules": ("pedacito/processes.py", "pedacito/subagent.py",
                    "pedacito/gui/jobs.py", "pedacito/daemon.py"),
        "resolver": "InstanceIdentity.workers_dir / project_state_dir(root)",
        "note": "background process records, subagent runs, worker queues",
    },
}


class InstanceError(RuntimeError):
    """Base error for instance identity, selection and lifecycle failures."""


class InstanceNameError(InstanceError):
    """An instance name is missing, reserved or not filesystem-safe."""


class InstanceExistsError(InstanceError):
    """An instance (or an unfamiliar path) already occupies the name."""


class InstanceNotFoundError(InstanceError):
    """The selected instance directory does not exist."""


class InstanceInvalidError(InstanceError):
    """A path is occupied by an unfamiliar/corrupt instance manifest."""


class InstanceSelectionError(InstanceError):
    """Instance selection failed closed instead of guessing or falling back."""


class InstanceLiveError(InstanceError):
    """Cleanup/restart refused because live or unrecognized resources exist."""


@dataclass(frozen=True)
class InstanceIdentity:
    """Immutable instance identity and resolved paths (frozen per process)."""

    name: str
    kind: str  # "personal" | "named" | "temporary"
    root: Path | None
    config_dir: Path
    state_dir: Path
    cache_dir: Path
    locks_dir: Path
    sockets_dir: Path
    workers_dir: Path
    tmp_dir: Path
    logs_dir: Path
    instances_dir: Path
    manifest_path: Path | None = None
    keyring_service: str = KEYRING_SERVICE

    @property
    def is_personal(self) -> bool:
        return self.kind == "personal"

    @property
    def temporary(self) -> bool:
        return self.kind == "temporary"

    @property
    def user_config(self) -> Path:
        return self.config_dir / "config.toml"

    @property
    def themes_file(self) -> Path:
        return self.config_dir / "themes.json"

    @property
    def browser_data_dir(self) -> Path:
        """Per-identity app-managed directory for the embedded browser shell.

        The native PySide6/QtWebEngine shell stores its persistent Chromium
        storage and cache under this directory.  Named and temporary instances
        isolate it under their own ``cache_dir``; personal keeps the legacy
        cache home beside config.  Tier-2 system browsers keep their own
        user-owned profiles, which Pedacito neither reads nor manages.
        """
        return self.cache_dir / "browser"

    def ensure_browser_data_dir(self) -> Path:
        """Create/validate the per-identity browser data directory fail-closed.

        Never follows a symlink or overwrites a non-directory, so the embedded
        shell cannot silently inherit a shared browser profile location.
        """
        path = self.browser_data_dir
        if path.is_symlink():
            raise InstanceInvalidError(
                f"browser data directory {path} is a symlink; refusing to follow it")
        if path.exists() and not path.is_dir():
            raise InstanceInvalidError(
                f"browser data path {path} is not a directory")
        try:
            path.mkdir(parents=True, mode=0o700, exist_ok=True)
        except OSError as exc:
            raise InstanceError(
                f"cannot prepare browser data directory {path}: {exc}") from exc
        if path.is_symlink() or not path.is_dir():
            raise InstanceInvalidError(
                f"browser data path {path} is not a safe directory")
        return path

    def project_state_dir(self, root: Path | str) -> Path:
        """Project state/caches directory for this instance.

        Personal keeps the historical ``<root>/.pedacito``.  Named and
        temporary instances isolate their project caches under
        ``<root>/.pedacito/instances/<name>`` so two instances never share
        an index database, checkpoints, locks or worker records.
        """
        base = Path(root) / ".pedacito"
        if self.is_personal:
            return base
        return base / INSTANCES_DIRNAME / self.name

    def project_cache_dir(self, root: Path | str) -> Path:
        """Alias for :meth:`project_state_dir` (project caches are state)."""
        return self.project_state_dir(root)

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "kind": self.kind,
            "personal": self.is_personal,
            "temporary": self.temporary,
            "root": _path_str(self.root),
            "config_dir": str(self.config_dir),
            "state_dir": str(self.state_dir),
            "cache_dir": str(self.cache_dir),
            "browser_data_dir": str(self.browser_data_dir),
            "locks_dir": str(self.locks_dir),
            "sockets_dir": str(self.sockets_dir),
            "workers_dir": str(self.workers_dir),
            "tmp_dir": str(self.tmp_dir),
            "logs_dir": str(self.logs_dir),
            "instances_dir": str(self.instances_dir),
            "manifest_path": _path_str(self.manifest_path),
            "user_config": str(self.user_config),
            "themes_file": str(self.themes_file),
            "keyring_service": self.keyring_service,
        }


@dataclass(frozen=True)
class InstanceInfo:
    """Inspection record: identity, manifest metadata and liveness."""

    identity: InstanceIdentity
    name: str
    kind: str
    temporary: bool
    instance_id: str
    created_at: float
    generation: int
    owner_pid: int
    owner_started_at: float | None
    owner_token: str
    restarted_at: float | None
    owner_alive: bool
    live: bool
    live_reasons: tuple[str, ...]

    def to_dict(self) -> dict:
        data = self.identity.to_dict()
        data.update({
            "instance_id": self.instance_id,
            "created_at": self.created_at,
            "generation": self.generation,
            "owner_pid": self.owner_pid,
            "owner_started_at": self.owner_started_at,
            "owner_token": self.owner_token,
            "restarted_at": self.restarted_at,
            "owner_alive": self.owner_alive,
            "live": self.live,
            "live_reasons": list(self.live_reasons),
        })
        return data


@dataclass(frozen=True)
class CleanupReport:
    """Result of a cleanup operation; skipped entries are never deleted."""

    removed: tuple[str, ...] = ()
    skipped: tuple[tuple[str, str], ...] = ()

    @property
    def removed_count(self) -> int:
        return len(self.removed)

    def to_dict(self) -> dict:
        return {
            "removed": list(self.removed),
            "skipped": [{"name": name, "reason": reason}
                        for name, reason in self.skipped],
        }


# ---------------------------------------------------------------------------
# Path primitives (stdlib-only mirror of pedacito.config.paths)
# ---------------------------------------------------------------------------

def _is_windows() -> bool:
    return os.name == "nt" or sys.platform == "win32"


def _env(env):
    return os.environ if env is None else env


def _personal_config_dir(env=None) -> Path:
    env_map = _env(env)
    if _is_windows():
        base = env_map.get("APPDATA") or (Path.home() / "AppData" / "Roaming")
        return Path(base) / "pedacito"
    return Path(env_map.get("XDG_CONFIG_HOME")
                or Path.home() / ".config") / "pedacito"


def _personal_state_dir(env=None) -> Path:
    env_map = _env(env)
    if _is_windows():
        base = env_map.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")
        return Path(base) / "pedacito"
    return Path(env_map.get("XDG_STATE_HOME")
                or Path.home() / ".local" / "state") / "pedacito"


def instances_root(instances_dir: Path | str | None = None, *, env=None) -> Path:
    """Root directory holding named/temporary instances."""
    if instances_dir is not None:
        return Path(instances_dir).expanduser()
    env_map = _env(env)
    raw = env_map.get(ENV_INSTANCES_DIR, "")
    if raw:
        return Path(str(raw)).expanduser()
    return _personal_state_dir(env_map) / INSTANCES_DIRNAME


def _path_str(path: Path | None) -> str | None:
    return None if path is None else str(path)


def personal_identity(*, env=None, instances_dir: Path | str | None = None
                      ) -> InstanceIdentity:
    """The backwards-compatible personal identity (no instance selected)."""
    config_dir = _personal_config_dir(env)
    state_dir = _personal_state_dir(env)
    root_dir = instances_root(instances_dir, env=env)
    return InstanceIdentity(
        name=DEFAULT_INSTANCE_NAME,
        kind="personal",
        root=None,
        config_dir=config_dir,
        state_dir=state_dir,
        # Existing user-level caches live beside config.toml; keep that.
        cache_dir=config_dir,
        locks_dir=state_dir / "locks",
        sockets_dir=state_dir / "sockets",
        workers_dir=state_dir / "workers",
        tmp_dir=state_dir / "tmp",
        logs_dir=state_dir / "logs",
        instances_dir=root_dir,
        manifest_path=None,
        keyring_service=KEYRING_SERVICE,
    )


def _make_identity(name: str, kind: str, instances_dir: Path) -> InstanceIdentity:
    root = instances_dir / name
    return InstanceIdentity(
        name=name,
        kind=kind,
        root=root,
        config_dir=root / "config",
        state_dir=root / "state",
        cache_dir=root / "cache",
        locks_dir=root / "locks",
        sockets_dir=root / "sockets",
        workers_dir=root / "workers",
        tmp_dir=root / "tmp",
        logs_dir=root / "logs",
        instances_dir=instances_dir,
        manifest_path=root / MANIFEST_NAME,
        keyring_service=f"{KEYRING_SERVICE}.instance.{name}",
    )


# ---------------------------------------------------------------------------
# Name validation
# ---------------------------------------------------------------------------

def is_valid_instance_name(name: object) -> bool:
    if not isinstance(name, str):
        return False
    if not _NAME_RE.fullmatch(name):
        return False
    if ".." in name or name.endswith("."):
        return False
    head = name.split(".", 1)[0].lower()
    if name in _RESERVED_NAMES or head in _RESERVED_NAMES:
        return False
    return True


def validate_instance_name(name: object) -> str:
    """Validate and return a safe instance name, or raise InstanceNameError."""
    if not isinstance(name, str) or not name:
        raise InstanceNameError("instance name must be a non-empty string")
    if name != name.strip():
        raise InstanceNameError(
            f"invalid instance name {name!r}: leading/trailing whitespace")
    if not is_valid_instance_name(name):
        if name in _RESERVED_NAMES:
            raise InstanceNameError(
                f"invalid instance name {name!r}: reserved name")
        raise InstanceNameError(
            f"invalid instance name {name!r}: use 1-64 lowercase letters, "
            "digits, '.', '_' or '-', starting with a letter or digit "
            "(and no '..' or trailing '.')")
    return name


# ---------------------------------------------------------------------------
# Process ownership helpers
# ---------------------------------------------------------------------------

def _linux_boot_time() -> float | None:
    try:
        for line in Path("/proc/stat").read_text(
                encoding="utf-8", errors="replace").splitlines():
            if line.startswith("btime "):
                return float(line.split()[1])
    except (OSError, ValueError, IndexError):
        return None
    return None


def _process_started_at(pid: int) -> float | None:
    """Best-effort process creation time (seconds since epoch) on Linux."""
    try:
        if not Path("/proc").is_dir():
            return None
        raw = Path(f"/proc/{int(pid)}/stat").read_text(
            encoding="utf-8", errors="replace")
        rest = raw.rsplit(")", 1)[1].split()
        ticks = int(rest[19])
        hz = float(os.sysconf("SC_CLK_TCK")) if hasattr(os, "sysconf") else 100.0
        if hz <= 0:
            hz = 100.0
        boot = _linux_boot_time()
        if boot is None:
            return None
        return boot + ticks / hz
    except (OSError, ValueError, IndexError, AttributeError):
        return None


def _pid_alive(pid: int, started_at: float | None = None) -> bool:
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if os.name == "nt" and sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes
            process_query_limited = 0x1000
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            handle = kernel32.OpenProcess(
                process_query_limited, False, pid)
            if not handle:
                return ctypes.get_last_error() == 5  # access denied = alive
            try:
                code = wintypes.DWORD()
                if kernel32.GetExitCodeProcess(
                        handle, ctypes.byref(code)):
                    return int(code.value) == 259  # STILL_ACTIVE
                return True
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    except OSError as exc:
        if exc.errno in (errno.ESRCH, errno.EINVAL):
            return False
        if exc.errno != errno.EPERM:
            return False
    if started_at is not None:
        current = _process_started_at(pid)
        if current is not None and abs(current - float(started_at)) > 1.0:
            return False  # PID was reused by a different process
    return True


def _current_owner() -> dict:
    pid = os.getpid()
    return {
        "owner_pid": pid,
        "owner_started_at": _process_started_at(pid),
        "owner_token": secrets.token_hex(16),
    }


def _owner_is_current(manifest: dict) -> bool:
    try:
        if int(manifest.get("owner_pid") or 0) != os.getpid():
            return False
    except (TypeError, ValueError):
        return False
    stored = manifest.get("owner_started_at")
    if stored is not None:
        current = _process_started_at(os.getpid())
        if current is not None and abs(current - float(stored)) > 1.0:
            return False
    return True


def _owner_alive(manifest: dict) -> bool:
    return _pid_alive(int(manifest.get("owner_pid") or 0),
                      manifest.get("owner_started_at"))


# ---------------------------------------------------------------------------
# Manifest read/write/validation
# ---------------------------------------------------------------------------

def _atomic_write_json(path: Path, data: dict) -> None:
    tmp = path.with_name(
        f".{path.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp")
    payload = (json.dumps(data, indent=2, sort_keys=True) + "\n").encode("utf-8")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def _validate_manifest_data(data: object, expected_name: str) -> dict:
    if not isinstance(data, dict):
        raise InstanceInvalidError(
            f"instance {expected_name!r} manifest is not a JSON object")
    version = data.get("schema_version")
    if isinstance(version, bool) or version != SCHEMA_VERSION:
        raise InstanceInvalidError(
            f"instance {expected_name!r} has unsupported schema_version "
            f"{version!r} (expected {SCHEMA_VERSION})")
    if data.get("name") != expected_name:
        raise InstanceInvalidError(
            f"instance manifest name {data.get('name')!r} does not match "
            f"directory {expected_name!r}")
    kind = data.get("kind")
    if kind not in ("named", "temporary"):
        raise InstanceInvalidError(
            f"instance {expected_name!r} has invalid kind {kind!r}")
    temporary = data.get("temporary")
    if not isinstance(temporary, bool) or temporary != (kind == "temporary"):
        raise InstanceInvalidError(
            f"instance {expected_name!r} has inconsistent temporary flag")
    instance_id = data.get("id")
    if not isinstance(instance_id, str) or not instance_id:
        raise InstanceInvalidError(
            f"instance {expected_name!r} manifest has no id")
    created = data.get("created_at")
    if isinstance(created, bool) or not isinstance(created, (int, float)):
        raise InstanceInvalidError(
            f"instance {expected_name!r} manifest has invalid created_at")
    generation = data.get("generation")
    if isinstance(generation, bool) or not isinstance(generation, int) \
            or generation < 1:
        raise InstanceInvalidError(
            f"instance {expected_name!r} manifest has invalid generation")
    owner_pid = data.get("owner_pid")
    if isinstance(owner_pid, bool) or not isinstance(owner_pid, int) \
            or owner_pid <= 0:
        raise InstanceInvalidError(
            f"instance {expected_name!r} manifest has invalid owner_pid")
    owner_started = data.get("owner_started_at")
    if owner_started is not None and (
            isinstance(owner_started, bool)
            or not isinstance(owner_started, (int, float))):
        raise InstanceInvalidError(
            f"instance {expected_name!r} manifest has invalid owner_started_at")
    token = data.get("owner_token")
    if not isinstance(token, str) or not token:
        raise InstanceInvalidError(
            f"instance {expected_name!r} manifest has no owner_token")
    restarted = data.get("restarted_at")
    if restarted is not None and (
            isinstance(restarted, bool)
            or not isinstance(restarted, (int, float))):
        raise InstanceInvalidError(
            f"instance {expected_name!r} manifest has invalid restarted_at")
    return data


def load_instance_manifest(name: str, *,
                           instances_dir: Path | str | None = None) -> dict:
    """Read and validate an instance manifest; never returns a guess."""
    validate_instance_name(name)
    root_dir = instances_root(instances_dir)
    root = root_dir / name
    if root.is_symlink():
        raise InstanceInvalidError(
            f"instance path {root} is a symlink; refusing to follow it")
    if not root.exists():
        raise InstanceNotFoundError(
            f"instance {name!r} does not exist under {root_dir}")
    if not root.is_dir():
        raise InstanceInvalidError(
            f"instance path {root} is not a directory")
    path = root / MANIFEST_NAME
    if path.is_symlink():
        raise InstanceInvalidError(
            f"instance manifest {path} is a symlink; refusing to follow it")
    if not path.exists():
        raise InstanceInvalidError(
            f"directory {root} has no {MANIFEST_NAME}; refusing to treat "
            "an unfamiliar directory as an instance")
    if not path.is_file():
        raise InstanceInvalidError(
            f"instance manifest {path} is not a regular file")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise InstanceInvalidError(
            f"cannot read instance manifest {path}: {exc}") from exc
    try:
        return _validate_manifest_data(data, name)
    except InstanceInvalidError:
        raise
    except Exception as exc:
        raise InstanceInvalidError(
            f"invalid instance manifest {path}: {exc}") from exc


def _identity_from_manifest(name: str, manifest: dict,
                            instances_dir: Path) -> InstanceIdentity:
    kind = "temporary" if manifest["temporary"] else "named"
    return _make_identity(name, kind, instances_dir)


def _live_reasons(identity: InstanceIdentity,
                  manifest: dict) -> tuple[tuple[str, str], ...]:
    reasons: list[tuple[str, str]] = []
    if manifest.get("temporary") and _owner_alive(manifest):
        code = "owner_self" if _owner_is_current(manifest) else "owner"
        reasons.append((
            code,
            f"temporary owner process {manifest.get('owner_pid')} is running",
        ))
    daemon_path = identity.state_dir / "daemon.json"
    if daemon_path.exists() or daemon_path.is_symlink():
        if daemon_path.is_symlink() or not daemon_path.is_file():
            reasons.append((
                "daemon",
                f"daemon discovery path {daemon_path} is not a regular file",
            ))
        else:
            try:
                data = json.loads(daemon_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, ValueError):
                reasons.append((
                    "daemon",
                    f"daemon discovery {daemon_path} cannot be verified",
                ))
            else:
                raw_pid = data.get("pid") if isinstance(data, dict) else None
                try:
                    pid = int(raw_pid or 0)
                except (TypeError, ValueError):
                    pid = 0
                # daemon.json records workspace._process_start_time ticks
                # rather than our epoch seconds; use a conservative liveness
                # check (a reused PID may keep cleanup refused, never unsafe).
                if pid <= 0:
                    reasons.append((
                        "daemon",
                        f"daemon discovery {daemon_path} has no valid pid",
                    ))
                elif _pid_alive(pid):
                    reasons.append((
                        "daemon",
                        f"daemon process {pid} is still running",
                    ))
    for label, path in (
            ("locks", identity.locks_dir),
            ("sockets", identity.sockets_dir),
            ("workers", identity.workers_dir)):
        if not (path.exists() or path.is_symlink()):
            continue
        if path.is_symlink() or not path.is_dir():
            reasons.append((
                label,
                f"{label} path {path} is not a directory",
            ))
            continue
        try:
            has_entries = next(path.iterdir(), None) is not None
        except OSError as exc:
            reasons.append((
                label,
                f"{label} directory {path} cannot be inspected: {exc}",
            ))
            continue
        if has_entries:
            reasons.append((
                label,
                f"{label} directory {path} contains active or unfamiliar entries",
            ))
    return tuple(reasons)


def _info_from_manifest(name: str, manifest: dict,
                        instances_dir: Path) -> InstanceInfo:
    identity = _identity_from_manifest(name, manifest, instances_dir)
    reasons = _live_reasons(identity, manifest)
    return InstanceInfo(
        identity=identity,
        name=name,
        kind=manifest["kind"],
        temporary=bool(manifest["temporary"]),
        instance_id=str(manifest["id"]),
        created_at=float(manifest["created_at"]),
        generation=int(manifest["generation"]),
        owner_pid=int(manifest["owner_pid"]),
        owner_started_at=(None if manifest.get("owner_started_at") is None
                          else float(manifest["owner_started_at"])),
        owner_token=str(manifest["owner_token"]),
        restarted_at=(None if manifest.get("restarted_at") is None
                      else float(manifest["restarted_at"])),
        owner_alive=_owner_alive(manifest),
        live=bool(reasons),
        live_reasons=tuple(message for _code, message in reasons),
    )


# ---------------------------------------------------------------------------
# Resolver / frozen identity
# ---------------------------------------------------------------------------

_LOCK = threading.RLock()
_FROZEN_IDENTITY: InstanceIdentity | None = None


def extract_instance_flag(argv) -> tuple[list[str], str | None]:
    """Remove ``--instance NAME`` / ``--instance=NAME`` from an argv list.

    Returned cleaned argv is passed to argparse; the explicit name is resolved
    before parser construction so config paths never load first.
    """
    args = [str(a) for a in (argv or [])]
    out: list[str] = []
    found: str | None = None
    i = 0
    while i < len(args):
        token = args[i]
        if token == "--":
            out.extend(args[i:])
            break
        value: str | None = None
        advance = 1
        if token == "--instance":
            if i + 1 >= len(args):
                raise InstanceNameError("--instance requires a name")
            value = args[i + 1]
            advance = 2
        elif token.startswith("--instance="):
            value = token.split("=", 1)[1]
        if value is not None:
            if not value or value.startswith("-"):
                raise InstanceNameError(
                    f"--instance requires a valid name, got {value!r}")
            if found is not None and found != value:
                raise InstanceSelectionError(
                    f"conflicting --instance values: {found!r} and {value!r}")
            found = value
            i += advance
            continue
        out.append(token)
        i += 1
    return out, found


def resolve_instance(name: str | None = None, *, env=None,
                     instances_dir: Path | str | None = None
                     ) -> InstanceIdentity:
    """Resolve an identity without caching it.

    ``name=None`` consults ``PEDACITO_INSTANCE``.  An empty/unset selection
    yields the backwards-compatible personal identity.  A non-empty selection
    is validated and loaded fail-closed: a missing, corrupt or foreign
    directory raises, and a temporary instance can only be selected by its
    owning live process.
    """
    env_map = _env(env)
    raw = name if name is not None else env_map.get(ENV_INSTANCE, "")
    if raw is None:
        raw = ""
    if not isinstance(raw, str):
        raise InstanceNameError(
            f"instance name must be a string, got {type(raw).__name__}")
    if raw == "":
        return personal_identity(env=env_map, instances_dir=instances_dir)
    validate_instance_name(raw)
    root_dir = instances_root(instances_dir, env=env_map)
    manifest = load_instance_manifest(raw, instances_dir=root_dir)
    if manifest["temporary"] and not _owner_is_current(manifest):
        if _owner_alive(manifest):
            reason = (
                f"temporary instance {raw!r} is owned by live process "
                f"{manifest.get('owner_pid')} and cannot be selected here")
        else:
            reason = (
                f"temporary instance {raw!r} is stale (owner process "
                f"{manifest.get('owner_pid')} is gone); clean or restart it")
        raise InstanceSelectionError(reason)
    return _identity_from_manifest(raw, manifest, root_dir)


def freeze_instance(name: str | None = None, *, env=None,
                    instances_dir: Path | str | None = None
                    ) -> InstanceIdentity:
    """Resolve and freeze the process-wide identity.

    Once frozen, a request for a different identity fails closed instead of
    silently switching configuration/state mid-process.
    """
    candidate = resolve_instance(
        name=name, env=env, instances_dir=instances_dir)
    with _LOCK:
        global _FROZEN_IDENTITY
        if _FROZEN_IDENTITY is not None:
            existing = _FROZEN_IDENTITY
            if _identity_key(existing) == _identity_key(candidate):
                return existing
            raise InstanceSelectionError(
                f"instance identity is already frozen as {existing.name!r}; "
                f"cannot switch to {candidate.name!r} in this process")
        _FROZEN_IDENTITY = candidate
        return candidate


def _identity_key(identity: InstanceIdentity) -> tuple:
    return (
        identity.kind,
        identity.name,
        str(identity.root) if identity.root is not None else "",
        str(identity.config_dir),
        str(identity.state_dir),
        str(identity.instances_dir),
    )


def freeze_for_cli(argv=None, *, explicit_name: str | None = None,
                   env=None) -> InstanceIdentity:
    """Freeze the identity early in CLI dispatch (before config/logging).

    Precedence: explicit ``--instance`` flag, then ``PEDACITO_INSTANCE``,
    then the compatible personal identity.  Failures raise InstanceError so
    the caller can exit 2 with a clear message and no traceback.
    """
    name = explicit_name
    if name is None and argv is not None:
        _cleaned, found = extract_instance_flag(argv)
        name = found
    return freeze_instance(name=name, env=env)


def get_instance_identity() -> InstanceIdentity:
    """The frozen process identity, resolving it on first use."""
    with _LOCK:
        global _FROZEN_IDENTITY
        if _FROZEN_IDENTITY is None:
            _FROZEN_IDENTITY = resolve_instance()
        return _FROZEN_IDENTITY


def frozen_identity() -> InstanceIdentity | None:
    """Return the already-frozen identity without resolving one (no I/O)."""
    with _LOCK:
        return _FROZEN_IDENTITY


def active_instance_for_paths() -> InstanceIdentity | None:
    """Selected non-personal identity for config paths, without freezing personal.

    Personal path helpers must stay environment-dynamic (e.g. a caller that
    changes XDG_CONFIG_HOME at runtime), so an unselected process returns
    ``None``.  A selected name is resolved and frozen here, fail-closed.
    """
    frozen = frozen_identity()
    if frozen is not None:
        return None if frozen.is_personal else frozen
    raw = os.environ.get(ENV_INSTANCE, "")
    if raw is None:
        raw = ""
    if not isinstance(raw, str):
        raise InstanceNameError(
            f"instance name must be a string, got {type(raw).__name__}")
    if raw == "":
        return None
    identity = freeze_instance(name=raw)
    return None if identity.is_personal else identity


def reset_instance_identity() -> None:
    """Clear the frozen identity (test/reload helper)."""
    with _LOCK:
        global _FROZEN_IDENTITY
        _FROZEN_IDENTITY = None


# ---------------------------------------------------------------------------
# Lifecycle: create / list / inspect / restart / cleanup
# ---------------------------------------------------------------------------

def create_instance(name: str | None = None, *, temporary: bool = False,
                    instances_dir: Path | str | None = None,
                    metadata: dict | None = None) -> InstanceInfo:
    """Create a new named or temporary instance, never overwriting anything."""
    if name is None:
        if not temporary:
            raise InstanceNameError("a name is required for a named instance")
        name = f"tmp-{os.getpid()}-{secrets.token_hex(4)}"
    validate_instance_name(name)
    if not isinstance(temporary, bool):
        raise InstanceError("temporary must be a boolean")
    root_dir = instances_root(instances_dir)
    if root_dir.exists() and not root_dir.is_dir():
        raise InstanceError(
            f"instances root {root_dir} exists and is not a directory")
    try:
        root_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    except OSError as exc:
        raise InstanceError(
            f"cannot create instances root {root_dir}: {exc}") from exc
    root = root_dir / name
    if root.exists() or root.is_symlink():
        if root.is_symlink() or not root.is_dir():
            raise InstanceExistsError(
                f"path {root} already exists and is not an instance; "
                "refusing to overwrite or delete it")
        manifest_path = root / MANIFEST_NAME
        if manifest_path.exists() and not manifest_path.is_symlink():
            raise InstanceExistsError(
                f"instance {name!r} already exists at {root}")
        raise InstanceExistsError(
            f"path {root} already exists without a valid instance manifest; "
            "refusing to overwrite or delete an unfamiliar directory")
    created = False
    try:
        os.mkdir(root, 0o700)
        created = True
        for subdir, _field in _SUBDIRS:
            os.mkdir(root / subdir, 0o700)
        os.mkdir(root / "cache" / "browser", 0o700)
        owner = _current_owner()
        manifest = {
            "schema_version": SCHEMA_VERSION,
            "name": name,
            "kind": "temporary" if temporary else "named",
            "temporary": bool(temporary),
            "id": secrets.token_hex(16),
            "created_at": time.time(),
            "generation": 1,
            "restarted_at": None,
            **owner,
        }
        if isinstance(metadata, dict) and metadata:
            manifest["metadata"] = metadata
        _atomic_write_json(root / MANIFEST_NAME, manifest)
        return _info_from_manifest(name, manifest, root_dir)
    except FileExistsError as exc:
        if created:
            shutil.rmtree(root, ignore_errors=True)
        raise InstanceExistsError(
            f"instance {name!r} was created concurrently at {root}") from exc
    except Exception:
        if created:
            shutil.rmtree(root, ignore_errors=True)
        raise


def list_instances(*, instances_dir: Path | str | None = None
                   ) -> list[InstanceInfo]:
    """Return valid stored instances sorted by name; unfamiliar paths skipped."""
    root_dir = instances_root(instances_dir)
    if not root_dir.exists() or not root_dir.is_dir():
        return []
    out: list[InstanceInfo] = []
    try:
        entries = sorted(root_dir.iterdir(), key=lambda p: p.name)
    except OSError:
        return []
    for entry in entries:
        if not is_valid_instance_name(entry.name):
            continue
        if entry.is_symlink() or not entry.is_dir():
            continue
        try:
            manifest = load_instance_manifest(
                entry.name, instances_dir=root_dir)
        except InstanceError:
            continue
        out.append(_info_from_manifest(entry.name, manifest, root_dir))
    return out


def inspect_instance(name: str, *,
                     instances_dir: Path | str | None = None) -> InstanceInfo:
    """Inspect one instance; missing/corrupt/foreign paths raise fail-closed."""
    validate_instance_name(name)
    root_dir = instances_root(instances_dir)
    manifest = load_instance_manifest(name, instances_dir=root_dir)
    return _info_from_manifest(name, manifest, root_dir)


def _remove_instance_root(root_dir: Path, name: str,
                          expected_manifest: dict) -> None:
    root = root_dir / name
    # Re-read and compare before removal: never delete if the manifest
    # changed between validation and deletion.
    current = load_instance_manifest(name, instances_dir=root_dir)
    if (current.get("id") != expected_manifest.get("id")
            or current.get("name") != name):
        raise InstanceSelectionError(
            f"instance {name!r} changed during cleanup; refusing to delete")
    if root.is_symlink() or not root.is_dir():
        raise InstanceInvalidError(
            f"instance path {root} is no longer a real directory; "
            "refusing to delete")
    try:
        shutil.rmtree(root)
    except OSError as exc:
        raise InstanceError(
            f"failed to remove instance {name!r} at {root}: {exc}") from exc


def cleanup_instance(name: str, *,
                     instances_dir: Path | str | None = None) -> CleanupReport:
    """Remove one explicitly named instance if it has no live resources.

    A temporary instance's owning process may release its own instance; any
    other live owner, live daemon, non-empty locks/sockets/workers directory
    or unrecognized directory refuses deletion.  Unfamiliar paths are never
    touched because only a valid manifest under the instances root is removed.
    """
    validate_instance_name(name)
    root_dir = instances_root(instances_dir)
    manifest = load_instance_manifest(name, instances_dir=root_dir)
    identity = _identity_from_manifest(name, manifest, root_dir)
    reasons = list(_live_reasons(identity, manifest))
    if manifest.get("temporary"):
        reasons = [reason for reason in reasons if reason[0] != "owner_self"]
    if reasons:
        detail = "; ".join(message for _code, message in reasons)
        raise InstanceLiveError(
            f"refusing to clean up instance {name!r}: {detail}")
    _remove_instance_root(root_dir, name, manifest)
    return CleanupReport(removed=(name,), skipped=())


def cleanup_stale(*, instances_dir: Path | str | None = None
                  ) -> CleanupReport:
    """Remove only stale temporary instances (dead owner, no live resources).

    Named instances, live temporary instances, corrupt manifests and
    unfamiliar files/directories are never deleted.
    """
    root_dir = instances_root(instances_dir)
    if not root_dir.exists() or not root_dir.is_dir():
        return CleanupReport()
    removed: list[str] = []
    skipped: list[tuple[str, str]] = []
    try:
        entries = sorted(root_dir.iterdir(), key=lambda p: p.name)
    except OSError:
        return CleanupReport()
    for entry in entries:
        if not is_valid_instance_name(entry.name):
            continue
        if entry.is_symlink() or not entry.is_dir():
            continue
        try:
            manifest = load_instance_manifest(
                entry.name, instances_dir=root_dir)
        except InstanceError as exc:
            skipped.append((entry.name, f"unrecognized or invalid: {exc}"))
            continue
        if not manifest.get("temporary"):
            continue
        identity = _identity_from_manifest(entry.name, manifest, root_dir)
        reasons = _live_reasons(identity, manifest)
        if reasons:
            skipped.append((
                entry.name,
                "; ".join(message for _code, message in reasons),
            ))
            continue
        try:
            _remove_instance_root(root_dir, entry.name, manifest)
        except InstanceError as exc:
            skipped.append((entry.name, str(exc)))
            continue
        removed.append(entry.name)
    return CleanupReport(removed=tuple(removed), skipped=tuple(skipped))


def _ensure_instance_dirs(root: Path, name: str) -> None:
    for subdir, _field in _SUBDIRS:
        path = root / subdir
        if path.is_symlink() or (path.exists() and not path.is_dir()):
            raise InstanceInvalidError(
                f"instance {name!r} path {path} is not a safe directory")
        try:
            path.mkdir(mode=0o700, exist_ok=True)
        except OSError as exc:
            raise InstanceError(
                f"cannot prepare instance {name!r} path {path}: {exc}") from exc
    browser_path = root / "cache" / "browser"
    if browser_path.is_symlink() or (
            browser_path.exists() and not browser_path.is_dir()):
        raise InstanceInvalidError(
            f"instance {name!r} path {browser_path} is not a safe directory")
    try:
        browser_path.mkdir(mode=0o700, exist_ok=True)
    except OSError as exc:
        raise InstanceError(
            f"cannot prepare instance {name!r} path {browser_path}: {exc}") from exc


def restart_instance(name: str, *,
                     instances_dir: Path | str | None = None) -> InstanceInfo:
    """Safely restart/refresh an instance without deleting live resources.

    Named instances keep config/state and bump their generation.  A stale
    temporary instance (dead owner) is validated, removed and recreated for
    the current owner.  Any live owner, live daemon or non-empty
    locks/sockets/workers directory raises InstanceLiveError.
    """
    validate_instance_name(name)
    root_dir = instances_root(instances_dir)
    manifest = load_instance_manifest(name, instances_dir=root_dir)
    identity = _identity_from_manifest(name, manifest, root_dir)
    reasons = list(_live_reasons(identity, manifest))
    if manifest.get("temporary"):
        if _owner_is_current(manifest):
            reasons = [reason for reason in reasons
                       if reason[0] != "owner_self"]
        if not _owner_alive(manifest):
            if reasons:
                detail = "; ".join(message for _code, message in reasons)
                raise InstanceLiveError(
                    f"refusing to restart instance {name!r}: {detail}")
            _remove_instance_root(root_dir, name, manifest)
            return create_instance(
                name, temporary=True, instances_dir=root_dir)
    if reasons:
        detail = "; ".join(message for _code, message in reasons)
        raise InstanceLiveError(
            f"refusing to restart instance {name!r}: {detail}")
    root = root_dir / name
    _ensure_instance_dirs(root, name)
    updated = dict(manifest)
    updated["generation"] = int(manifest["generation"]) + 1
    updated["restarted_at"] = time.time()
    _atomic_write_json(root / MANIFEST_NAME, updated)
    return _info_from_manifest(name, updated, root_dir)


@contextmanager
def temporary_instance(name: str | None = None, *,
                       instances_dir: Path | str | None = None):
    """Own a temporary instance for the lifetime of a ``with`` block."""
    info = create_instance(name, temporary=True, instances_dir=instances_dir)
    try:
        yield info.identity
    finally:
        try:
            cleanup_instance(info.name, instances_dir=instances_dir)
        except InstanceError:
            # Live/unfamiliar resources are intentionally left in place.
            pass


__all__ = [
    "CleanupReport",
    "DEFAULT_INSTANCE_NAME",
    "ENV_INSTANCE",
    "ENV_INSTANCES_DIR",
    "INSTANCES_DIRNAME",
    "InstanceError",
    "InstanceExistsError",
    "InstanceIdentity",
    "InstanceInfo",
    "InstanceInvalidError",
    "InstanceLiveError",
    "InstanceNameError",
    "InstanceNotFoundError",
    "InstanceSelectionError",
    "KEYRING_SERVICE",
    "MANIFEST_NAME",
    "PATH_SURFACES",
    "SCHEMA_VERSION",
    "active_instance_for_paths",
    "cleanup_instance",
    "cleanup_stale",
    "create_instance",
    "extract_instance_flag",
    "freeze_for_cli",
    "freeze_instance",
    "frozen_identity",
    "get_instance_identity",
    "inspect_instance",
    "instances_root",
    "is_valid_instance_name",
    "list_instances",
    "load_instance_manifest",
    "personal_identity",
    "reset_instance_identity",
    "resolve_instance",
    "restart_instance",
    "temporary_instance",
    "validate_instance_name",
]
